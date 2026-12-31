"""Blood gateway + isolated Bitcoin Core functional acceptance.

Build Blood first, then run:
  python scripts/blood-regtest.py --gateway artifacts/solo-windows.exe --output artifacts/new-run

The gateway is the supplied native Blood executable. No Node backend or RPC proxy
is started. Every miner runs in a separate Python process over real Stratum TCP.
Passing this functional profile does not authorize a mainnet release.
"""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
GENESIS = '0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206'
DIFF_ONE = 0xffff << 208
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
# Acceptance traffic must reach the owned loopback listeners directly even if
# the controller inherits HTTP_PROXY from a developer shell.
DIRECT_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ORACLE_SPEC = importlib.util.spec_from_file_location('bitcoin_oracle', ROOT / 'scripts' / 'bitcoin-oracle.py')
ORACLE = importlib.util.module_from_spec(_ORACLE_SPEC)
_ORACLE_SPEC.loader.exec_module(ORACLE)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def gateway_target(raw):
    if raw[:2] == b'MZ':
        if len(raw) < 0x40:
            raise ValueError('The supplied Blood executable has a truncated PE header')
        pe_offset = struct.unpack_from('<I', raw, 0x3c)[0]
        if pe_offset + 6 > len(raw) or raw[pe_offset:pe_offset + 4] != b'PE\0\0':
            raise ValueError('The supplied Blood executable has an invalid PE header')
        if struct.unpack_from('<H', raw, pe_offset + 4)[0] != 0x8664:
            raise ValueError('Expected Windows/amd64 Blood executable')
        return 'Windows/amd64'
    if raw[:4] != b'\x7fELF':
        raise ValueError('The supplied gateway must be a Windows PE or Linux ELF executable')
    if len(raw) < 64 or raw[4] != 2 or raw[5] != 1:
        raise ValueError('Expected a 64-bit little-endian ELF executable')
    if struct.unpack_from('<H', raw, 18)[0] != 62:
        raise ValueError('Expected Linux/x86_64 Blood executable')
    if struct.unpack_from('<H', raw, 16)[0] not in (2, 3):
        raise ValueError('Expected an ELF executable, not a relocatable object or shared library')
    if struct.unpack_from('<Q', raw, 24)[0] == 0:
        raise ValueError('The Linux Blood executable has no entry point')
    return 'Linux/x86_64'


def save_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    temporary.replace(path)


def capture_sources(root=ROOT):
    root = Path(root)
    paths = set((root / 'backend' / 'blood').rglob('*.blood'))
    paths.update((root / 'frontend' / 'web').glob('*'))
    paths.update((root / 'scripts').glob('*.py'))
    paths.update((root / 'scripts').glob('*.sh'))
    paths.update(root / item for item in [
        'backend/blood/package.blood', 'backend/blood/package.lock', 'scripts/blood-regtest.py',
        'scripts/bitcoin-oracle.py', 'scripts/healthcheck.py', 'tests/blood-regtest.test.py',
        'scripts/test-repository-layout.py', 'tests/independent-miner.test.py', 'tests/web.test.mjs',
        'Dockerfile', '.dockerignore', 'docker-compose.yml',
        'docker-compose.umbrel.yml', 'docker-compose.server.yml', 'config.umbrel.json', '.env.example',
        '.github/workflows/ci.yml', '.github/workflows/docker-publish.yml'])
    files = {str(path.relative_to(root)).replace('\\', '/'): sha256_file(path)
             for path in sorted(paths) if path.is_file()}
    for required in ['backend/blood/main.blood', 'backend/blood/package.blood', 'backend/blood/package.lock']:
        if required not in files:
            raise ValueError('Missing candidate source: ' + required)
    encoded = json.dumps(files, sort_keys=True, separators=(',', ':')).encode('utf8')
    return {'sha256': hashlib.sha256(encoded).hexdigest(), 'fileCount': len(files), 'files': files}


def compact_target(bits):
    if not isinstance(bits, int) or isinstance(bits, bool) or not 0 <= bits < 2 ** 32:
        raise ValueError('Invalid compact target type/range')
    exponent, coefficient = bits >> 24, bits & 0x7fffff
    if bits & 0x800000 or not coefficient:
        raise ValueError('Negative or zero compact target')
    target = coefficient >> (8 * (3 - exponent)) if exponent <= 3 else coefficient << (8 * (exponent - 3))
    if not 0 < target < 2 ** 256:
        raise ValueError('Compact target overflow or underflow')
    return target


def work_targets(difficulty, bits):
    with localcontext() as context:
        context.prec = 100
        assigned = Decimal(str(difficulty))
        if not assigned.is_finite() or assigned <= 0:
            raise ValueError('Assigned difficulty must be positive and finite')
        share = int(Decimal(DIFF_ONE) / assigned)
    network = compact_target(bits)
    # Mining must meet both targets. A rejection probe must fail both: Core
    # candidates remain valid when the assigned share difficulty is harder.
    return min(share, network), max(share, network)


def previous_wire(text):
    if not isinstance(text, str) or len(text) != 64 or any(
            character not in '0123456789abcdefABCDEF' for character in text):
        raise ValueError('Stratum previous hash must be exactly 64 hex characters')
    encoded = bytes.fromhex(text)
    if len(encoded) != 32:
        raise ValueError('Stratum previous hash must contain 32 bytes')
    return b''.join(encoded[index:index + 4][::-1] for index in range(0, 32, 4))


def validate_configure(extensions, options, receipt):
    assert receipt.get('error') is None and isinstance(receipt.get('result'), dict), receipt
    result = receipt['result']
    for extension in extensions:
        if extension != 'version-rolling':
            assert extension in result and result[extension] is False, receipt
    if 'version-rolling' not in extensions:
        assert result.get('version-rolling') is not True, receipt
        return 0
    assert result.get('version-rolling') is True, receipt
    text = result.get('version-rolling.mask')
    assert isinstance(text, str) and len(text) == 8 and all(
        character in '0123456789abcdefABCDEF' for character in text), receipt
    mask = int(text, 16)
    requested = int(options.get('version-rolling.mask', 'ffffffff'), 16)
    assert mask & ~requested == 0, 'Server enabled bits outside the requested version mask'
    assert mask.bit_count() >= options.get('version-rolling.min-bit-count', 0), receipt
    return mask


def expected_cases(widths):
    cases = ['core-identity', 'gateway-readiness-p2p', 'stratum-standard-segwit',
             'stratum-bip310', 'stratum-coalesced-frames', 'core-new-block-refresh',
             'core-longpoll-without-p2p', 'core-restart-cookie-recovery',
             'reject-wrong-network', 'reject-wrong-authentication']
    cases += ['extranonce-' + str(width) for width in widths]
    return cases + ['candidate-statistics-restart', 'dashboard-api', 'gateway-submission-receipts', 'gateway-stop']


def validate_pipeline(responses, identifiers, extension):
    assert len(responses) == len(identifiers), 'Missing or extra coalesced responses'
    assert all(isinstance(item, dict) and type(item.get('id')) is int
               for item in responses), 'Invalid response id type'
    assert sorted(item['id'] for item in responses) == sorted(identifiers), 'Duplicate or missing response id'
    for response in responses:
        validate_configure([extension], {}, response)


def validate_persistent_snapshot(info, rows, block):
    for key, expected in [('acceptedBlocks', 1), ('rejectedBlocks', 0), ('resetEpoch', 1)]:
        assert type(info.get(key)) is int and info[key] == expected, (key, info)
    assert isinstance(rows, list) and len(rows) == 1, rows
    row = rows[0]
    for key, expected in [('hash', block['hash']), ('worker', block['worker']),
                          ('height', block['height']), ('reward', block['coinbaseSatoshis']),
                          ('status', 'accepted')]:
        assert row.get(key) == expected and type(row[key]) is type(expected), (key, row, block)


def gateway_json(api_port, path):
    with DIRECT_HTTP.open(f'http://127.0.0.1:{api_port}{path}', timeout=2) as response:
        assert response.status == 200, response.status
        return json.load(response)


def acceptance_status(report):
    expected = report.get('expectedCases', [])
    cases = report.get('cases', [])
    return 'passed' if (expected and not report.get('error') and
                        [case.get('id') for case in cases] == expected and
                        all(case.get('status') == 'passed' for case in cases) and
                        report.get('cleanupCompleted') is True and
                        report.get('sourcesUnchanged') is True and
                        report.get('gatewayUnchanged') is True) else 'failed'


def wait_for(label, check, seconds=45):
    deadline, last = time.monotonic() + seconds, None
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
        except (OSError, RuntimeError, ValueError) as error:
            last = str(error)
        time.sleep(0.1)
    raise TimeoutError(f'{label}: {last or "condition remained false"}')


class Core:
    def __init__(self, port, directory):
        self.port, self.directory = port, Path(directory)

    @property
    def cookie_path(self):
        return self.directory / 'regtest' / '.cookie'

    def rpc(self, method, params=None, wallet=None, timeout=30):
        # Re-read every call: a Core restart rotates this file.
        cookie = self.cookie_path.read_text(encoding='utf8').strip()
        url = f'http://127.0.0.1:{self.port}/'
        if wallet:
            url += 'wallet/' + urllib.parse.quote(wallet, safe='')
        request = urllib.request.Request(url, json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': method,
            'params': [] if params is None else params}).encode('utf8'), {
                'Content-Type': 'application/json',
                'Authorization': 'Basic ' + base64.b64encode(cookie.encode('utf8')).decode('ascii')})
        try:
            response = DIRECT_HTTP.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            status = response.status
            result = json.load(response)
        if result.get('id') != 1 or result.get('error') is not None or status != 200:
            raise RuntimeError(f'Core RPC {method}: HTTP {status}, error={result.get("error")}')
        return result['result']


class Miner:
    def __init__(self, config, events, rolling=False, suffix='primary'):
        self.config, self.events, self.rolling = config, events, rolling
        self.worker = config['address'] + '.' + suffix
        self.sock = socket.create_connection(('127.0.0.1', config['stratumPort']), timeout=10)
        self.sock.settimeout(0.5)
        self.buffer, self.messages, self.counter = b'', [], 10
        self.advertised_difficulty, self.job_difficulties, self.mask = None, {}, 0
        self.configuration = None
        if rolling:
            options = {'version-rolling.mask': config.get('requestedVersionMask', '1fffe000'),
                       'version-rolling.min-bit-count': config.get('minimumBitCount', 1)}
            self.send(1, 'mining.configure', [['version-rolling'], options])
            result = self.wait(lambda item: item.get('id') == 1)
            self.mask = validate_configure(['version-rolling'], options, result)
            assert self.mask and self.mask & ~0x1fffe000 == 0, result
            self.configuration = {'requested': options, 'response': result}
        subscribe = json.dumps({'id': 2, 'method': 'mining.subscribe',
                                'params': ['blood-independent-regtest/1.0']}).encode() + b'\n'
        # Blank lines and an intentionally split JSON frame cross real TCP writes.
        self.sock.sendall(b'\n\n' + subscribe[:17])
        time.sleep(0.03)
        self.sock.sendall(subscribe[17:])
        self.send(3, 'mining.authorize', [self.worker, 'x'])
        subscription = self.wait(lambda item: item.get('id') == 2)
        authorization = self.wait(lambda item: item.get('id') == 3)
        assert subscription.get('error') is None and authorization.get('result') is True, (subscription, authorization)
        self.ex1, self.ex2_size = subscription['result'][1:]
        assert len(bytes.fromhex(self.ex1)) == config['extranonce1Bytes'], subscription
        assert self.ex2_size == config['extranonce2Bytes'], subscription
        difficulty = self.wait(lambda item: item.get('method') == 'mining.set_difficulty')
        assert difficulty['params'][0] > 0, difficulty

    def close(self):
        self.sock.close()

    def send(self, identifier, method, params):
        message = {'id': identifier, 'method': method, 'params': params}
        self.events('send', {'worker': self.worker, **message})
        self.sock.sendall(json.dumps(message, separators=(',', ':')).encode() + b'\n')

    def wait(self, predicate, seconds=45):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for index, message in enumerate(self.messages):
                if predicate(message):
                    return self.messages.pop(index)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError('Blood gateway closed the Stratum connection')
            self.buffer += chunk
            assert len(self.buffer) <= 1024 * 1024, 'Unbounded Stratum frame from gateway'
            while b'\n' in self.buffer:
                line, self.buffer = self.buffer.split(b'\n', 1)
                if not line.strip():
                    continue
                message = json.loads(line)
                if message.get('method') == 'mining.set_difficulty':
                    self.advertised_difficulty = message['params'][0]
                elif message.get('method') == 'mining.set_version_mask':
                    self.mask = int(message['params'][0], 16)
                elif message.get('method') == 'mining.notify':
                    assert self.advertised_difficulty is not None, 'notify preceded assigned difficulty'
                    assert len(message['params']) == 9, message
                    self.job_difficulties[message['params'][0]] = self.advertised_difficulty
                self.events('receive', {'worker': self.worker, **message})
                self.messages.append(message)
        raise TimeoutError('Timed out waiting for Stratum response/job')

    def request(self, method, params):
        self.counter += 1
        identifier = self.counter
        self.send(identifier, method, params)
        return self.wait(lambda item: item.get('id') == identifier)

    def job_on(self, parent):
        return self.wait(lambda item: item.get('method') == 'mining.notify' and
                         previous_wire(item['params'][1])[::-1].hex() == parent)['params']

    def header_prefix(self, job, ex2):
        coinbase = bytes.fromhex(job[2] + self.ex1 + ex2 + job[3])
        root = ORACLE.sha256d(coinbase)
        for branch in job[4]:
            encoded = bytes.fromhex(branch)
            assert len(encoded) == 32
            root = ORACLE.sha256d(root + encoded)
        version, version_bits = int(job[5], 16), 0
        if self.rolling:
            version_bits = self.mask & -self.mask
            version = (version & ~self.mask) | version_bits
        prefix = (struct.pack('<I', version) + previous_wire(job[1]) + root +
                  struct.pack('<II', int(job[7], 16), int(job[6], 16)))
        mining_target, accepted_target = work_targets(self.job_difficulties[job[0]], int(job[6], 16))
        return prefix, coinbase, version_bits, mining_target, accepted_target

    def mine(self, core, index=0, expected_txids=(), expected_fees=0, wrong_owner=False):
        parent = core.rpc('getbestblockhash')
        job = self.job_on(parent)
        ex2 = ((0x80ff01a55a7fe100 + index) & ((1 << (8 * self.ex2_size)) - 1)).to_bytes(self.ex2_size, 'big').hex()
        prefix, coinbase, version_bits, target, _ = self.header_prefix(job, ex2)
        other, other_prefix, other_target = None, None, None
        try:
            if wrong_owner:
                other = Miner(self.config, self.events, self.rolling, 'different-connection')
                other_job = other.job_on(parent)
                other_prefix, _, _, _, other_target = other.header_prefix(other_job, ex2)
                assert other.ex1 != self.ex1, 'Different connections reused extranonce1'
            started = time.monotonic()
            for nonce in range(0x100000000):
                if nonce % 65536 == 0 and time.monotonic() - started > 60:
                    raise TimeoutError('Assigned difficulty exceeded the independent miner budget')
                header = prefix + struct.pack('<I', nonce)
                digest = ORACLE.sha256d(header)
                if int.from_bytes(digest, 'little') > target:
                    continue
                if other_prefix and int.from_bytes(ORACLE.sha256d(other_prefix + struct.pack('<I', nonce)), 'little') <= other_target:
                    continue
                break
            else:
                raise RuntimeError('Independent miner exhausted nonce range')
            params = [self.worker, job[0], ex2, job[7], f'{nonce:08x}']
            if self.rolling:
                params.append(f'{version_bits:08x}')
            wrong_response = None
            if other:
                wrong_params = [other.worker, *params[1:]]
                wrong_response = other.request('mining.submit', wrong_params)
                assert wrong_response.get('result') is not True and wrong_response.get('error'), wrong_response
                assert wrong_response['error'][0] in (21, 23, 24), wrong_response
            response = self.request('mining.submit', params)
            assert response.get('result') is True and response.get('error') is None, response
            block_hash = digest[::-1].hex()
            def active():
                block = core.rpc('getblock', [block_hash, 2])
                return block if block['confirmations'] > 0 and core.rpc('getblockhash', [block['height']]) == block_hash else None
            block = wait_for('Core active-chain acceptance ' + block_hash, active)
            raw = bytes.fromhex(core.rpc('getblock', [block_hash, 0]))
            raw_header, transactions = ORACLE.decode_block(raw)
            assert raw_header == header and transactions[0]['stripped'] == coinbase
            coinbase_input = transactions[0]['inputs'][0]
            assert ORACLE.bip34_height(coinbase_input['script']) == block['height']
            assert bytes.fromhex(self.ex1 + ex2) in coinbase_input['script']
            assert 2 <= len(coinbase_input['script']) <= 100
            assert [tx['txid'] for tx in transactions] == [tx['txid'] for tx in block['tx']]
            assert [tx['wtxid'] for tx in transactions] == [tx['hash'] for tx in block['tx']]
            assert [tx['txid'] for tx in transactions[1:]] == list(expected_txids)
            script = core.rpc('getaddressinfo', [self.config['address']], 'blood-audit')['scriptPubKey']
            paid = sum(output['value'] for output in transactions[0]['outputs'] if output['script'].hex() == script)
            subsidy = 5_000_000_000 >> (block['height'] // 150)
            assert paid == subsidy + expected_fees
            assert sum(output['value'] for output in transactions[0]['outputs']) == paid
            stripped_size = len(raw) - sum(len(tx['raw']) - len(tx['stripped']) for tx in transactions)
            weight = stripped_size * 3 + len(raw)
            assert weight == block['weight'] and weight <= 4_000_000
            witness_verified = False
            if transactions[0]['hasWitness']:
                witness_root = ORACLE.merkle_root([bytes(32)] + [bytes.fromhex(tx['wtxid'])[::-1] for tx in transactions[1:]])
                assert len(coinbase_input['witness']) == 1 and len(coinbase_input['witness'][0]) == 32
                commitment = bytes.fromhex('6a24aa21a9ed') + ORACLE.sha256d(witness_root + coinbase_input['witness'][0])
                commitments = [output['script'] for output in transactions[0]['outputs'] if output['script'].startswith(bytes.fromhex('6a24aa21a9ed'))]
                assert commitments and commitments[-1].startswith(commitment)
                witness_verified = True
            assert not expected_txids or witness_verified
            next_job = self.job_on(block_hash)
            assert next_job[8] is True, 'A new chain tip did not produce clean_jobs=true'
            # Once the new parent is published, the old job is stale. The gateway
            # checks parent ownership before duplicate detection on active jobs.
            replay = self.request('mining.submit', params)
            assert replay.get('result') is not True and replay.get('error') and replay['error'][0] == 21, replay
            zero_alias = None
            if not self.rolling:
                zero_alias = self.request('mining.submit', params + ['00000000'])
                assert zero_alias.get('result') is not True and zero_alias.get('error') and zero_alias['error'][0] == 21, zero_alias
            block_path = Path(self.config['directory']) / (block_hash + '.block')
            block_path.write_bytes(raw)
            return {'hash': block_hash, 'height': block['height'], 'parent': parent,
                    'header': header.hex(), 'jobId': job[0], 'worker': self.worker,
                    'versionRolling': self.rolling, 'configuration': self.configuration,
                    'version': f'{int.from_bytes(header[:4], "little"):08x}',
                    'extranonce1': self.ex1, 'extranonce2': ex2, 'nonce': nonce,
                    'assignedDifficulty': self.job_difficulties[job[0]], 'hashAttempts': nonce + 1,
                    'stratumSubmit': response, 'duplicateAfterClean': replay,
                    'duplicateExplicitZero': zero_alias,
                    'wrongConnectionSubmit': wrong_response, 'transactionCount': len(transactions),
                    'transactionIds': [tx['txid'] for tx in transactions], 'feeTxids': list(expected_txids),
                    'coinbaseSatoshis': paid, 'expectedFeeSatoshis': expected_fees,
                    'witnessCommitmentVerified': witness_verified, 'blockWeight': weight,
                    'rawBlockFile': str(block_path), 'rawBlockSha256': hashlib.sha256(raw).hexdigest(),
                    'independentRawTransactionsVerified': True, 'bip34Verified': True,
                    'activeChainCheck': {'hash': core.rpc('getblockhash', [block['height']]),
                                         'confirmations': block['confirmations']}}
        finally:
            if other:
                other.close()


def miner_worker(config_path):
    config = json.loads(Path(config_path).read_text(encoding='utf8'))
    directory = Path(config['directory'])
    report = {'pid': os.getpid(), 'startedAt': now(), 'status': 'running', 'mode': config['mode']}
    miners = []
    with (directory / 'stratum.jsonl').open('w', encoding='utf8', buffering=1) as log:
        def event(name, data):
            log.write(json.dumps({'at': now(), 'event': name, **data}) + '\n')
        try:
            if config['mode'] == 'pipeline':
                identifiers, extension = list(range(1000, 1096)), 'coalesced-probe'
                messages = [{'id': identifier, 'method': 'mining.configure',
                             'params': [[extension], {}]} for identifier in identifiers]
                leading_blank_lines = 96
                encoded = b'\n' * leading_blank_lines + b''.join(
                    json.dumps(item, separators=(',', ':')).encode() + b'\n' for item in messages)
                with socket.create_connection(('127.0.0.1', config['stratumPort']), timeout=5) as sock:
                    sock.settimeout(0.2)
                    for item in messages:
                        event('send', item)
                    # No following write is allowed to wake an owner that strands
                    # complete buffered lines after its per-iteration work limit.
                    started = time.monotonic()
                    sock.sendall(encoded)
                    buffer, responses, deadline = b'', [], time.monotonic() + 5
                    while len(responses) < len(identifiers) and time.monotonic() < deadline:
                        try:
                            chunk = sock.recv(65536)
                        except socket.timeout:
                            continue
                        assert chunk, 'Gateway closed before all coalesced responses'
                        buffer += chunk
                        assert len(buffer) <= 1024 * 1024, 'Unbounded coalesced response frame'
                        while b'\n' in buffer:
                            line, buffer = buffer.split(b'\n', 1)
                            if line.strip():
                                response = json.loads(line)
                                event('receive', response)
                                responses.append(response)
                    report.update(requestCount=len(messages), responseCount=len(responses),
                                  leadingBlankLines=leading_blank_lines,
                                  bytesSent=len(encoded), tcpWrites=1, followingWrites=0,
                                  elapsedSeconds=round(time.monotonic() - started, 6),
                                  responseIds=[item['id'] for item in responses])
                    validate_pipeline(responses, identifiers, extension)
                    assert not buffer.strip(), 'Unterminated response after complete pipeline'
            elif config['mode'] == 'configure':
                extensions = config.get('extensions', ['unsupported-blood-acceptance'])
                options = config.get('options', {})
                with socket.create_connection(('127.0.0.1', config['stratumPort']), timeout=5) as sock:
                    sock.settimeout(5)
                    message = {'id': 1, 'method': 'mining.configure', 'params': [extensions, options]}
                    event('send', message)
                    sock.sendall(json.dumps(message).encode() + bytes([10]))
                    buffer = b''
                    while bytes([10]) not in buffer:
                        chunk = sock.recv(65536)
                        assert chunk, 'Gateway closed before the configure response'
                        buffer += chunk
                        assert len(buffer) <= 65536
                    receipt = json.loads(buffer.split(bytes([10]), 1)[0])
                    assert receipt.get('id') == 1, receipt
                    event('receive', receipt)
                    mask = validate_configure(extensions, options, receipt)
                    report.update(extensions=extensions, options=options, response=receipt, negotiatedMask=f'{mask:08x}')
            elif config['mode'] == 'no-job':
                try:
                    sock = socket.create_connection(('127.0.0.1', config['stratumPort']), timeout=2)
                except (ConnectionRefusedError, TimeoutError):
                    report.update(noJob=True, connected=False)
                else:
                    with sock:
                        sock.settimeout(0.2)
                        for message in [
                            {'id': 1, 'method': 'mining.subscribe', 'params': ['blood-negative-probe']},
                            {'id': 2, 'method': 'mining.authorize', 'params': [config['address'] + '.negative', 'x']}]:
                            sock.sendall(json.dumps(message).encode() + b'\n')
                        buffer, observed, deadline = b'', [], time.monotonic() + 2
                        while time.monotonic() < deadline:
                            try:
                                chunk = sock.recv(65536)
                            except socket.timeout:
                                continue
                            if not chunk:
                                break
                            buffer += chunk
                            while b'\n' in buffer:
                                line, buffer = buffer.split(b'\n', 1)
                                if line.strip():
                                    message = json.loads(line)
                                    assert message.get('method') != 'mining.notify', 'Invalid RPC/network published work'
                                    observed.append(message)
                        report.update(noJob=True, connected=True, responses=observed)
            else:
                miner = Miner(config, event, config.get('rolling', False))
                miners.append(miner)
                core = Core(config['rpcPort'], config['coreDirectory'])
                if config['mode'] in ['refresh', 'longpoll']:
                    parent = core.rpc('getbestblockhash')
                    initial = miner.job_on(parent)
                    before = None
                    if config['mode'] == 'longpoll':
                        wait_for('Gateway real longpoll command armed', lambda:
                                 gateway_json(config['apiPort'], '/api/info').get('longpollArmed') is True, 10)
                        before = gateway_json(config['apiPort'], '/api/info')
                        assert type(before.get('longpollHints')) is int, before
                    started = time.monotonic()
                    generated = core.rpc('generatetoaddress', [1, config['fundingAddress']])[0]
                    update = miner.job_on(generated)
                    assert update[8] is True and update[0] != initial[0]
                    report.update(initialParent=parent, generatedHash=generated,
                                  refreshedJobId=update[0], cleanJobs=update[8],
                                  refreshSeconds=round(time.monotonic() - started, 6))
                    if before is not None:
                        def woken():
                            after = gateway_json(config['apiPort'], '/api/info')
                            return after if after.get('longpollHints', -1) > before['longpollHints'] else None
                        after = wait_for('Successful real Core longpoll wake', woken, 15)
                        report.update(longpollHintsBefore=before['longpollHints'],
                                      longpollHintsAfter=after['longpollHints'],
                                      p2pConfigured=False, ordinaryRefreshStillEnabled=True)
                else:
                    report['block'] = miner.mine(core, config.get('index', 0), config.get('expectedTxids', []),
                                                 config.get('expectedFees', 0), config.get('wrongOwner', False))
            report['status'] = 'passed'
        except BaseException as error:
            report.update(status='failed', error=str(error), traceback=traceback.format_exc())
        finally:
            for miner in miners:
                miner.close()
            report['completedAt'] = now()
            save_json(directory / 'result.json', report)
    return 0 if report['status'] == 'passed' else 1


class Acceptance:
    def __init__(self, args):
        self.args, self.directory = args, Path(args.output).resolve()
        self.directory.mkdir(parents=True, exist_ok=False)
        self.gateway = Path(args.gateway).resolve(strict=True)
        self.bitcoind = Path(shutil.which(args.bitcoind) or args.bitcoind).resolve(strict=True)
        self.children, self.handles, self.gateways, self.ports, self.blocks = [], [], [], set(), []
        self.core, self.core_child, self.core_generation = None, None, 0
        self.widths = [int(item) for item in args.extranonce_widths.split(',')]
        assert self.widths and len(set(self.widths)) == len(self.widths) and all(1 <= value <= 8 for value in self.widths)
        raw = self.gateway.read_bytes()
        target = gateway_target(raw)
        assert self.gateway.name.lower() not in ['node.exe', 'python.exe', 'bitcoind.exe'], 'Supply the compiled Blood gateway'
        expected = expected_cases(self.widths)
        self.report = {'schemaVersion': 1, 'profile': 'noncetake-blood-real-core', 'status': 'running',
                       'mainnetReleaseAllowed': False, 'productionAcceptance': 'not-evaluated',
                       'acceptanceScope': 'Named Blood gateway/Core functional cases on isolated regtest only',
                       'startedAt': now(), 'controllerPid': os.getpid(), 'platform': platform.platform(),
                       'target': target, 'python': sys.version, 'network': 'regtest',
                       'gateway': {'path': str(self.gateway), 'sha256': sha256_file(self.gateway)},
                       'bitcoind': {'path': str(self.bitcoind), 'sha256': sha256_file(self.bitcoind),
                                   'version': subprocess.check_output([str(self.bitcoind), '--version'],
                                              creationflags=NO_WINDOW, timeout=15).decode('utf8').splitlines()[0]},
                       'source': capture_sources(), 'expectedCases': expected, 'cases': [],
                       'extranonceWidths': self.widths, 'fullWidthCoverage': set(self.widths) == set(range(1, 9)),
                       'cleanupCompleted': False, 'ownedProcesses': [], 'unverified': [
                           'Linux strict directory sync/WAL concurrency/power loss',
                           'mainnet policy/retarget historical consensus boundary',
                           '48-72 hour endurance',
                           'full 64-pair extranonce matrix', 'VarDiff retarget timing',
                           'candidate/statistics kill at every durable boundary',
                           'strict longpoll-only latency attribution and malformed P2P fallback',
                           'HTTP dashboard/admin authentication',
                           'slow readers, global backpressure and connection ceilings']}
        blood = Path(os.environ.get('BLOOD_EXE', ROOT / 'artifacts' / 'blood.exe')).resolve()
        if blood.is_file():
            self.report['bloodToolchain'] = {
                'path': str(blood), 'sha256': sha256_file(blood),
                'version': subprocess.check_output([str(blood), '--version'], timeout=15,
                                                   creationflags=NO_WINDOW).decode('utf8').strip()}
        self.save()

    def save(self):
        save_json(self.directory / 'blood-regtest-summary.json', self.report)

    @contextmanager
    def case(self, identifier):
        record = {'id': identifier, 'status': 'running', 'startedAt': now(), 'evidence': {}}
        self.report['cases'].append(record)
        self.save()
        try:
            yield record['evidence']
            record['status'] = 'passed'
            print('PASS ' + identifier, flush=True)
        except BaseException as error:
            record.update(status='failed', error=str(error), traceback=traceback.format_exc())
            if isinstance(error, TimeoutError):
                record['timedOut'] = True
            raise
        finally:
            record['completedAt'] = now()
            self.save()

    def port(self):
        while True:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            if port not in self.ports:
                self.ports.add(port)
                return port

    def start(self, name, command, env=None):
        stdout = (self.directory / (name + '.stdout.log')).open('ab', buffering=0)
        stderr = (self.directory / (name + '.stderr.log')).open('ab', buffering=0)
        self.handles.extend([stdout, stderr])
        child = subprocess.Popen(list(map(str, command)), cwd=ROOT, env=env,
                                 stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                 creationflags=NO_WINDOW)
        record = {'label': name, 'pid': child.pid, 'command': list(map(str, command)),
                  'startedAt': now(), 'executablePath': str(Path(command[0]).resolve()),
                  'stdout': str(self.directory / (name + '.stdout.log')),
                  'stderr': str(self.directory / (name + '.stderr.log'))}
        self.children.append((child, record))
        self.report['ownedProcesses'].append(record)
        self.save()
        return child

    def start_core(self):
        self.core_generation += 1
        command = [str(self.bitcoind), '-regtest', '-server=1', f'-datadir={self.core.directory}',
                   '-listen=1', '-bind=127.0.0.1', f'-port={self.p2p_port}', '-connect=0',
                   '-dnsseed=0', '-discover=0', '-rpcbind=127.0.0.1', '-rpcallowip=127.0.0.1',
                   f'-rpcport={self.core.port}', '-fallbackfee=0.00001', '-dbcache=64', '-par=1',
                   '-printtoconsole=1', '-checkmempool=1', '-checkblockindex=1']
        self.core_child = self.start('core-' + str(self.core_generation), command)
        info = wait_for('Core RPC startup', lambda: self.core.rpc('getblockchaininfo'))
        assert info['chain'] == 'regtest' and self.core.rpc('getblockhash', [0]) == GENESIS
        return info

    def stop_core(self):
        assert self.core_child and self.core_child.poll() is None
        self.core.rpc('stop')
        self.core_child.wait(timeout=15)
        assert self.core_child.returncode == 0

    def gateway_env(self, directory, api_port, stratum_port, ex1=4, ex2=8):
        prefixes = ('BITCOIN_', 'STRATUM_', 'P2P_', 'DIFFICULTY_', 'EXTRANONCE', 'BLOCK_SUBMIT_')
        explicit = {'NONCETAKE_CONFIG', 'SOLO_POOL_CONFIG', 'DOTENV_CONFIG_PATH', 'NETWORK', 'API_HOST', 'API_PORT',
                    'DATABASE_PATH', 'POOL_IDENTIFIER', 'LOG_LEVEL', 'CORS_ORIGIN', 'p2p_fast_peer_uuid'}
        env = {key: value for key, value in os.environ.items()
               if key not in explicit and not key.startswith(prefixes)}
        env.update({'NONCETAKE_CONFIG': '', 'SOLO_POOL_CONFIG': '', 'DOTENV_CONFIG_PATH': str(self.directory / 'empty.env'),
                    'NETWORK': 'regtest', 'API_HOST': '127.0.0.1', 'API_PORT': str(api_port),
                    'STRATUM_HOST': '127.0.0.1', 'STRATUM_PORT': str(stratum_port),
                    'STRATUM_MAX_CONNECTIONS': '64', 'DATABASE_PATH': str(directory / 'pool.sqlite'),
                    'BLOCK_SUBMIT_DATA_DIR': str(directory), 'P2P_FAST_DATA_DIR': str(directory),
                    'P2P_FAST_PEER_UUID': '', 'p2p_fast_peer_uuid': '',
                    'BITCOIN_P2P_FAST_PEER': f'127.0.0.1:{self.p2p_port}', 'BITCOIN_P2P_FAST_PEERS': '',
                    'BITCOIN_RPC_URL': 'http://127.0.0.1', 'BITCOIN_RPC_PORT': str(self.core.port),
                    'BITCOIN_RPC_USER': '', 'BITCOIN_RPC_PASSWORD': '',
                    'BITCOIN_RPC_COOKIEFILE': str(self.core.cookie_path), 'BITCOIN_RPC_TIMEOUT': '2000',
                    'BITCOIN_LONGPOLL_TIMEOUT_MS': '10000', 'BITCOIN_RPC_FAILURE_GRACE_MS': '1000',
                    'BITCOIN_GBT_EVENT_MIN_INTERVAL_MS': '100', 'EXTRANONCE1_BYTES': str(ex1), 'EXTRANONCE2_BYTES': str(ex2),
                    'POOL_IDENTIFIER': 'Blood-Core-Acceptance', 'LOG_LEVEL': 'debug', 'CORS_ORIGIN': '',
                    'BLOCK_SUBMIT_SHUTDOWN_TIMEOUT_MS': '5000', 'BLOCK_SUBMIT_RETRY_DELAY_MS': '250',
                    'DIFFICULTY_DEFAULT': '0.00001', 'DIFFICULTY_MIN': '0.00001',
                    'DIFFICULTY_MAX': '1000000000000', 'DIFFICULTY_RETARGET_INTERVAL_SECONDS': '86400'})
        return env

    def start_gateway(self, name, overrides=None, ex1=4, ex2=8):
        directory = self.directory / (name + '-state')
        directory.mkdir()
        api_port, stratum_port = self.port(), self.port()
        env = self.gateway_env(directory, api_port, stratum_port, ex1, ex2)
        env.update(overrides or {})
        child = self.start(name, [str(self.gateway)], env)
        info = {'name': name, 'child': child, 'apiPort': api_port, 'stratumPort': stratum_port,
                'directory': directory, 'extranonce1Bytes': ex1, 'extranonce2Bytes': ex2, 'env': env}
        self.gateways.append(info)
        return info

    def restart_gateway(self, gateway, name):
        assert gateway['child'].poll() is not None, 'Stop the owned gateway before reusing its state'
        (gateway['directory'] / 'STOP').unlink(missing_ok=True)
        child = self.start(name, [str(self.gateway)], gateway['env'])
        restarted = {**gateway, 'name': name, 'child': child}
        self.gateways.append(restarted)
        return restarted

    def ready(self, gateway):
        try:
            response = DIRECT_HTTP.open(
                f'http://127.0.0.1:{gateway["apiPort"]}/api/health/ready', timeout=2)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            status, body = response.status, json.load(response)
        return status == 200 and body.get('ready') is True

    def wait_ready(self, gateway):
        def check():
            if gateway['child'].poll() is not None:
                raise AssertionError(f'Blood gateway exited with {gateway["child"].returncode}; inspect {gateway["name"]}.stderr.log')
            return self.ready(gateway)
        return wait_for('Blood gateway readiness', check)

    def run_miner(self, name, gateway, mode='mine', **extra):
        directory = self.directory / name
        directory.mkdir()
        config = {'directory': str(directory), 'mode': mode, 'stratumPort': gateway['stratumPort'],
                  'apiPort': gateway['apiPort'],
                  'rpcPort': self.core.port, 'coreDirectory': str(self.core.directory),
                  'address': self.wpkh, 'fundingAddress': self.funding,
                  'extranonce1Bytes': gateway['extranonce1Bytes'],
                  'extranonce2Bytes': gateway['extranonce2Bytes'], **extra}
        save_json(directory / 'config.json', config)
        child = self.start(name, [sys.executable, str(Path(__file__).resolve()),
                                  '--miner-worker', str(directory / 'config.json')])
        try:
            code = child.wait(timeout=120)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=10)
            raise TimeoutError('Independent miner exceeded 120 seconds: ' + name)
        result_path = directory / 'result.json'
        result = json.loads(result_path.read_text(encoding='utf8')) if result_path.is_file() else {}
        assert code == 0 and result.get('status') == 'passed', json.dumps(result, indent=2)
        assert result['pid'] == child.pid and child.pid != gateway['child'].pid and child.pid != os.getpid()
        if result.get('block'):
            self.blocks.append(result['block'])
        return result

    def stop_gateway(self, gateway, require_graceful=False):
        child = gateway['child']
        requested = now()
        if child.poll() is None:
            (gateway['directory'] / 'STOP').write_text('acceptance stop request\n', encoding='utf8')
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.terminate()
                child.wait(timeout=10)
                if require_graceful:
                    raise AssertionError('Blood did not honor STOP within 10 seconds')
        if require_graceful:
            assert child.returncode == 0, child.returncode
        return {'pid': child.pid, 'stopRequestedAt': requested, 'completedAt': now(),
                'exitCode': child.returncode, 'gracefulRequired': require_graceful}

    def negative_startup(self, name, overrides):
        gateway = self.start_gateway(name, overrides)
        observed_ready = False
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                observed_ready = observed_ready or self.ready(gateway)
            except (OSError, ValueError):
                pass
            assert not observed_ready, 'Invalid startup configuration reported ready'
            if gateway['child'].poll() is not None:
                break
            time.sleep(0.1)
        result = self.run_miner(name + '-probe', gateway, mode='no-job')
        stopped = self.stop_gateway(gateway)
        return {'everReady': observed_ready, 'noJobProbe': result, 'process': stopped}

    def execute(self):
        try:
            (self.directory / 'empty.env').write_text('', encoding='utf8')
            core_directory = self.directory / 'core-data'
            core_directory.mkdir()
            self.core = Core(self.port(), core_directory)
            self.p2p_port = self.port()
            with self.case('core-identity') as evidence:
                chain = self.start_core()
                self.core.rpc('createwallet', ['blood-audit'])
                self.funding = self.core.rpc('getnewaddress', ['funding', 'bech32'], 'blood-audit')
                self.wpkh = self.core.rpc('getnewaddress', ['blood-wpkh', 'bech32'], 'blood-audit')
                self.taproot = self.core.rpc('getnewaddress', ['blood-taproot', 'bech32m'], 'blood-audit')
                self.core.rpc('generatetoaddress', [101, self.funding])
                source = self.core.rpc('listunspent', [101, 9999999, [self.funding]], 'blood-audit')[0]
                amount = int(Decimal(str(source['amount'])) * 100_000_000)
                txid, vout, fees = source['txid'], source['vout'], []
                for _ in range(3):
                    amount -= 3300
                    raw = self.core.rpc('createrawtransaction', [[{'txid': txid, 'vout': vout}],
                                                               {self.funding: amount / 100_000_000}])
                    signed = self.core.rpc('signrawtransactionwithwallet', [raw], 'blood-audit')
                    assert signed['complete']
                    txid = self.core.rpc('sendrawtransaction', [signed['hex']])
                    fees.append(txid)
                    vout = 0
                template = wait_for('Real SegWit fee transactions in Core GBT', lambda:
                                    (value if len(value['transactions']) == 3 else None)
                                    if (value := self.core.rpc('getblocktemplate', [{'rules': ['segwit']}])) else None)
                assert [item['txid'] for item in template['transactions']] == fees
                assert all(item['txid'] != item['hash'] for item in template['transactions'])
                evidence.update(chain=chain['chain'], genesis=self.core.rpc('getblockhash', [0]),
                                corePid=self.core_child.pid, directory=str(core_directory),
                                height=self.core.rpc('getblockcount'), realSegwitTxids=fees,
                                feesSatoshis=9900, gbtCoinbaseValue=template['coinbasevalue'])
            with self.case('gateway-readiness-p2p') as evidence:
                gateway = self.start_gateway('gateway')
                self.wait_ready(gateway)
                peers = wait_for('Real Core P2P handshake', lambda: self.core.rpc('getpeerinfo'))
                assert all(peer['inbound'] for peer in peers), peers
                evidence.update(gatewayPid=gateway['child'].pid, ready=True, peers=peers,
                                gatewayExecutable=str(self.gateway), apiPort=gateway['apiPort'],
                                stratumPort=gateway['stratumPort'])
            with self.case('stratum-standard-segwit') as evidence:
                evidence.update(self.run_miner('miner-standard', gateway, expectedTxids=fees,
                                              expectedFees=9900, wrongOwner=True))
            with self.case('stratum-bip310') as evidence:
                evidence.update(self.run_miner('miner-bip310', gateway, rolling=True, address=self.taproot, index=1))
                evidence['narrowMaskMiner'] = self.run_miner(
                    'miner-bip310-narrow', gateway, rolling=True, requestedVersionMask='00002000', index=2)
                evidence['unknownExtension'] = self.run_miner('miner-configure-unknown', gateway, mode='configure')
            with self.case('stratum-coalesced-frames') as evidence:
                evidence.update(self.run_miner('miner-coalesced-frames', gateway, mode='pipeline'))
            with self.case('core-new-block-refresh') as evidence:
                evidence.update(self.run_miner('miner-refresh', gateway, mode='refresh'))
            with self.case('core-longpoll-without-p2p') as evidence:
                longpoll = self.start_gateway('gateway-longpoll', {
                    'BITCOIN_P2P_FAST_PEER': '', 'BITCOIN_P2P_FAST_PEERS': ''})
                self.wait_ready(longpoll)
                evidence.update(self.run_miner('miner-longpoll', longpoll, mode='longpoll'))
                evidence['stopped'] = self.stop_gateway(longpoll, require_graceful=True)
            with self.case('core-restart-cookie-recovery') as evidence:
                old_cookie = self.core.cookie_path.read_bytes()
                old_pid, gateway_pid = self.core_child.pid, gateway['child'].pid
                self.stop_core()
                def not_ready():
                    try:
                        return not self.ready(gateway)
                    except (OSError, ValueError):
                        return False
                wait_for('Gateway readiness withdrawal after Core stop', not_ready, 15)
                chain = self.start_core()
                try:
                    self.core.rpc('loadwallet', ['blood-audit'])
                except RuntimeError as error:
                    assert 'already loaded' in str(error), error
                self.wait_ready(gateway)
                assert old_cookie != self.core.cookie_path.read_bytes(), 'Core cookie did not rotate'
                assert gateway['child'].pid == gateway_pid and gateway['child'].poll() is None
                recovered = self.run_miner('miner-recovered', gateway, index=2)
                evidence.update(oldCorePid=old_pid, newCorePid=self.core_child.pid,
                                sameGatewayPid=gateway_pid, cookieRotated=True,
                                recoveredChain=chain['chain'], recoveredMiner=recovered)
            with self.case('reject-wrong-network') as evidence:
                evidence.update(self.negative_startup('gateway-wrong-network', {'NETWORK': 'mainnet'}))
            with self.case('reject-wrong-authentication') as evidence:
                evidence.update(self.negative_startup('gateway-wrong-auth', {
                    'BITCOIN_RPC_COOKIEFILE': '', 'BITCOIN_RPC_USER': 'acceptance-invalid',
                    'BITCOIN_RPC_PASSWORD': secrets.token_hex(16)}))
            for width in self.widths:
                with self.case('extranonce-' + str(width)) as evidence:
                    matrix = self.start_gateway('gateway-extranonce-' + str(width), ex1=width, ex2=width)
                    self.wait_ready(matrix)
                    if width == 1:
                        started = time.monotonic()
                        for _ in range(300):
                            assert self.ready(matrix), 'HTTP polling exhausted one-byte extranonce capacity'
                        evidence['httpPolling'] = {'requests': 300, 'allReady': True,
                                                  'elapsedSeconds': round(time.monotonic() - started, 6)}
                    result = self.run_miner('miner-extranonce-' + str(width), matrix, index=width + 2)
                    evidence.update(extranonce1Bytes=width, extranonce2Bytes=width, miner=result,
                                    stopped=self.stop_gateway(matrix, require_graceful=True))
            with self.case('candidate-statistics-restart') as evidence:
                persistent = self.start_gateway('gateway-persistence')
                self.wait_ready(persistent)
                mined = self.run_miner('miner-persistence', persistent, index=20)['block']
                def persisted(instance):
                    info = gateway_json(instance['apiPort'], '/api/info')
                    rows = gateway_json(instance['apiPort'], '/api/blocks')
                    if info.get('acceptedBlocks') != 1 or len(rows) != 1:
                        return None
                    validate_persistent_snapshot(info, rows, mined)
                    return {'info': info, 'blocks': rows}
                before = wait_for('Initial persistent block receipt', lambda: persisted(persistent), 10)
                first_stop = self.stop_gateway(persistent, require_graceful=True)
                database = persistent['directory'] / 'pool.sqlite.blood.sqlite'
                assert database.is_file(), 'Blood did not create its dedicated persistent statistics database'
                restarted = self.restart_gateway(persistent, 'gateway-persistence-restart')
                self.wait_ready(restarted)
                loaded = wait_for('Persisted block after restart with no recovery envelope',
                                  lambda: persisted(restarted), 10)
                second_stop = self.stop_gateway(restarted, require_graceful=True)
                candidate_path = persistent['directory'] / (mined['hash'] + '.candidate.json')
                save_json(candidate_path, {
                    'hash': mined['hash'], 'block': Path(mined['rawBlockFile']).read_bytes().hex(),
                    'worker': mined['worker'], 'height': mined['height'], 'value': mined['coinbaseSatoshis']})
                malformed = persistent['directory'] / ('0' * 64 + '.candidate.json')
                malformed.write_text('{invalid envelope', encoding='utf8')
                malformed_digest = sha256_file(malformed)
                replayed = self.restart_gateway(restarted, 'gateway-persistence-replay')
                self.wait_ready(replayed)
                wait_for('Recovered duplicate candidate removal', lambda: not candidate_path.exists(), 15)
                after = wait_for('Idempotent replay statistics', lambda: persisted(replayed), 10)
                time.sleep(0.6)
                repeated = persisted(replayed)
                assert repeated is not None and after['blocks'] == loaded['blocks'] == before['blocks']
                assert malformed.is_file() and sha256_file(malformed) == malformed_digest
                evidence.update(block=mined, before=before, afterCleanRestart=loaded,
                                afterCandidateReplay=after, afterFurtherScans=repeated,
                                candidateConsumed=True, malformedRetainedUnchanged=True,
                                firstStop=first_stop, secondStop=second_stop, database=str(database),
                                stopped=self.stop_gateway(replayed, require_graceful=True))
            with self.case('dashboard-api') as evidence:
                config = gateway_json(gateway['apiPort'], '/api/config')
                network = gateway_json(gateway['apiPort'], '/api/network')
                pool = gateway_json(gateway['apiPort'], '/api/pool')
                info = gateway_json(gateway['apiPort'], '/api/info')
                chart = gateway_json(gateway['apiPort'], '/api/info/chart')
                assert config['network'] == 'regtest' and config['name'] == 'NonceTake'
                assert network['ready'] is True and network['difficulty'] > 0
                assert pool['totalMiners'] == 0 and pool['totalHashRate'] >= 0
                assert info['uptime'] and info['blockData'] and chart
                for row in info['blockData']:
                    assert row['rewardSatoshis'] == row['reward'] and row['minerAddress']
                evidence.update(config=config, network=network, pool=pool, info=info, chart=chart)
            with self.case('gateway-submission-receipts') as evidence:
                def receipts():
                    found = {}
                    for instance in self.gateways:
                        path = self.directory / (instance['name'] + '.stdout.log')
                        for line in path.read_text(encoding='utf8', errors='replace').splitlines():
                            try:
                                item = json.loads(line)
                            except ValueError:
                                continue
                            if item.get('event') == 'submitblock' and item.get('hash'):
                                # Preserve the original successful receipt if recovery
                                # later logs a duplicate submit for the same hash.
                                if item.get('result') is None and 'result' in item:
                                    found.setdefault(item['hash'], item)
                    return found if all(block['hash'] in found for block in self.blocks) else None
                received = wait_for('Gateway submitblock result receipts', receipts, 10)
                for block in self.blocks:
                    receipt = received[block['hash']]
                    assert 'result' in receipt and receipt['result'] is None, receipt
                    active = self.core.rpc('getblock', [block['hash']])
                    assert active['confirmations'] > 0 and self.core.rpc('getblockhash', [active['height']]) == block['hash']
                    block['gatewaySubmitblockReceipt'] = receipt
                    block['finalChainCheck'] = {'height': active['height'], 'confirmations': active['confirmations'],
                                                'activeChainHash': block['hash']}
                evidence.update(acceptedBlocks=self.blocks, finalHeight=self.core.rpc('getblockcount'),
                                finalTip=self.core.rpc('getbestblockhash'), verifiedChain=self.core.rpc('verifychain', [4, 0]))
                assert evidence['verifiedChain'] is True
            with self.case('gateway-stop') as evidence:
                evidence.update(self.stop_gateway(gateway, require_graceful=True))
        except BaseException as error:
            self.report.update(error=str(error), traceback=traceback.format_exc())
            print(traceback.format_exc(), flush=True)
        finally:
            self.cleanup()
        return 0 if self.report['status'] == 'passed' else 1

    def cleanup(self):
        errors = []
        for gateway in reversed(self.gateways):
            try:
                self.stop_gateway(gateway)
            except Exception as error:
                errors.append(str(error))
        if self.core_child and self.core_child.poll() is None:
            try:
                self.stop_core()
            except Exception as error:
                errors.append(str(error))
        for child, record in reversed(self.children):
            if child.poll() is None:
                try:
                    child.terminate()
                    child.wait(timeout=5)
                    record['cleanupEscalated'] = True
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
                    record['cleanupKilled'] = True
                except Exception as error:
                    errors.append(str(error))
            record.update(exitCode=child.poll(), exited=child.poll() is not None, observedExitedAt=now())
        for handle in self.handles:
            handle.close()
        self.report['cleanupCompleted'] = not errors and all(child.poll() is not None for child, _ in self.children)
        if errors:
            self.report['cleanupErrors'] = errors
        try:
            self.report['finalSource'] = capture_sources()
            self.report['sourcesUnchanged'] = self.report['source'] == self.report['finalSource']
            self.report['gatewayUnchanged'] = self.report['gateway']['sha256'] == sha256_file(self.gateway)
        except Exception as error:
            self.report.update(sourcesUnchanged=False, gatewayUnchanged=False, provenanceError=str(error))
        self.report['status'] = acceptance_status(self.report)
        self.report['completedAt'] = now()
        self.report['caseCounts'] = {
            'expected': len(self.report['expectedCases']), 'executed': len(self.report['cases']),
            'passed': sum(case['status'] == 'passed' for case in self.report['cases']),
            'failed': sum(case['status'] == 'failed' for case in self.report['cases']),
            'notRun': len(self.report['expectedCases']) - len(self.report['cases'])}
        self.save()
        print('REPORT ' + str(self.directory / 'blood-regtest-summary.json'), flush=True)
        print('CLEANUP ' + str(self.report['cleanupCompleted']), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gateway', help='Compiled Windows/amd64 PE or Linux/x86_64 ELF Blood executable')
    parser.add_argument('--output', help='A new evidence directory; existing data is never overwritten')
    parser.add_argument('--bitcoind', default=os.environ.get('BITCOIND_PATH') or
                        (r'C:\Program Files\Bitcoin\daemon\bitcoind.exe' if os.name == 'nt' else 'bitcoind'))
    parser.add_argument('--extranonce-widths', default='1,2,3,4,5,6,7,8',
                        help='Comma-separated diagonal widths to execute (default covers every width 1-8)')
    parser.add_argument('--miner-worker', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.miner_worker:
        return miner_worker(args.miner_worker)
    if not args.gateway or not args.output:
        parser.error('--gateway and --output are required')
    if Path(args.output).exists():
        parser.error('--output must be a new directory; refusing to overwrite prior evidence')
    try:
        widths = [int(item) for item in args.extranonce_widths.split(',')]
    except ValueError:
        parser.error('--extranonce-widths must contain integers 1-8')
    if not widths or len(set(widths)) != len(widths) or not all(1 <= item <= 8 for item in widths):
        parser.error('--extranonce-widths must contain unique integers 1-8')
    return Acceptance(args).execute()


if __name__ == '__main__':
    raise SystemExit(main())
