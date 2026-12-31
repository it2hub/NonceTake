# Build and test from source

This repository ships source and tests. Install the tools below and produce fresh results for the exact checkout you intend to run. Downloaded tools, binaries, caches, logs and acceptance receipts belong in ignored directories.

## Requirements

- Linux/x86_64 for the documented Docker/CI target, or Windows/amd64 for native development.
- Blood **0.0.28**, including its matching standard library. Keep `backend/blood/package.lock`; it fixes dependency revisions and hashes.
- Clang, the target platform C/C++ headers and libraries, and the native linker.
- Python **3.10+** and Node.js **20+**. The Python scripts use the standard library; dashboard tests use Node's built-in test runner. No project `npm install` step is required.
- Bitcoin Core **31.0** for matching isolated regtest verification. Install `bitcoind` independently. Docker and Compose are needed only for container work.

## Linux toolchain

On an Ubuntu 24.04 development machine, install Node.js 20+ separately and make it available on PATH, then run:

```sh
sudo apt-get update
sudo apt-get install --yes --no-install-recommends ca-certificates clang curl lld libsqlite3-dev pkg-config python3
git clone https://github.com/it2hub/NonceTake.git
cd NonceTake
mkdir -p artifacts/toolchains/blood-0.0.28
curl --fail --location --retry 3 https://github.com/anomalyco/blood/releases/download/v0.0.28/blood-0.0.28-linux-x86_64.tar.gz --output artifacts/toolchains/blood-0.0.28.tar.gz
echo '6722f48ec0407017595c0539682077132385607710f1657e3766884a6483365b  artifacts/toolchains/blood-0.0.28.tar.gz' | sha256sum --check --strict
tar -xzf artifacts/toolchains/blood-0.0.28.tar.gz -C artifacts/toolchains/blood-0.0.28
export PATH="$PWD/artifacts/toolchains/blood-0.0.28:$PATH"
export BLOOD_STD_STORE="$PWD/artifacts/toolchains/blood-0.0.28/std-store"
export BLOOD_TOOLCHAIN=local
blood --version
python3 --version
node --version
```

The Linux archive contains `blood` and `std-store` at its root. The Windows archive has a different layout; see [WINDOWS-TESTING.md](WINDOWS-TESTING.md). Internet access is required for tool downloads and dependency content not already available in the compiler store. Do not bypass a checksum failure.

## Native checks, tests and release build

From the repository root:

```sh
mkdir -p artifacts
export BLOOD_NO_VERDICT_CACHE=1
cd backend/blood
blood --db ../../artifacts/check-db check
blood --db ../../artifacts/check-db lint
blood --db ../../artifacts/test-db test --engine native
blood --db ../../artifacts/build-db build --release -o ../../artifacts/noncetake
cd ../..
python3 scripts/test-repository-layout.py
python3 tests/blood-regtest.test.py
python3 tests/independent-miner.test.py
node --test tests/web.test.mjs
```

Require exit code zero from every command. Inspect the native receipt in `artifacts/test-db/test-runs/` for failed, skipped, refused and cached counts. `BLOOD_NO_VERDICT_CACHE=1` requests actual execution. For an existing compiler database, `blood --db <directory> load .` explicitly loads current source before checking it.

VM tests are useful for pure functions; refused host-effect tests do not establish native verification. Do not substitute a partial VM run for native testing. If actionlint is installed separately:

```sh
actionlint .github/workflows/ci.yml .github/workflows/docker-publish.yml
```

## HTTP and Stratum process smoke test

After building, from the repository root:

```sh
python3 scripts/smoke-test.py --gateway artifacts/noncetake --output artifacts/smoke-new
```

This starts the gateway without a Bitcoin node and checks HTTP routes, CORS, real Stratum traffic, worker/session ownership, exclusive database ownership and controlled shutdown. Use a new output directory each time. Windows uses a STOP file; Linux uses SIGTERM.

## Isolated Bitcoin Core regtest

Install Bitcoin Core separately and verify its distribution using the publisher's checksums. The controller creates fresh regtest data and manages its own Core, gateway and miner processes. A running mainnet node is not required.

```sh
export BLOOD_EXE="$(command -v blood)"
python3 scripts/blood-regtest.py --gateway artifacts/noncetake --bitcoind /absolute/path/to/bitcoind --output artifacts/core-regtest-new
```

The output directory must not exist. Require exit code zero, `status=passed`, every expected case executed and passed, `sourcesUnchanged=true`, `gatewayUnchanged=true`, and `cleanupCompleted=true` in `blood-regtest-summary.json`. Inspect process exit codes, submission receipts, Core active-chain checks and chain verification. A share acknowledgement alone does not prove Core accepted a block.

The default extranonce run covers diagonal widths 1 through 8, not all 64 pairs. The controller includes real TCP, P2P/RPC refresh, SegWit and BIP310, wrong network/authentication, node restart and cookie recovery, persistent candidate/statistics recovery and dashboard checks.

## Docker and GitHub workflows

```sh
docker build --tag noncetake:local .
```

The Dockerfile installs the pinned compiler, runs source/native/Python/dashboard checks, builds the gateway and runs its process smoke test. To run isolated Core verification through the build stage:

```sh
docker build --target blood-toolchain --tag noncetake:build .
mkdir -p artifacts/docker-core
docker run --rm --volume "$PWD/artifacts/docker-core:/evidence" noncetake:build sh /app/scripts/ci-core.sh /evidence/run-new
```

Both GitHub workflows are manual. **Check and test source** validates source without building an image. **Build and publish Docker image** runs its own build, runtime-image smoke and Linux Core verification before optional GHCR publication. It does not wait for source CI. Running either workflow is separate from pushing source.

For an existing bitcoind server, follow [SERVER-TESTING.md](SERVER-TESTING.md). Keep credentials in an ignored `.env` or private configuration. `.env.example` and `config.umbrel.json` are sanitized templates; replace empty/placeholder credentials locally.

## Verification boundaries

This source release does not establish production readiness. These boundaries remain unverified or incomplete:

- GitHub-hosted workflows, actual Linux image build/pull, GHCR publication and deployment against a server's existing node.
- Linux strict directory sync, concurrent WAL behavior, power-loss recovery and forced termination at every candidate/statistics durability boundary.
- POSIX signal shutdown in the deployed container and 48–72 hours of sustained operation with fault recovery.
- The complete 64-pair extranonce matrix, full VarDiff timing with real miners, slow readers, global backpressure and connection ceilings under load.
- Full historical mainnet fast-header/retarget boundaries, malformed P2P fallback and latency attribution.
- Real-browser interaction and broad hardware-miner compatibility. Peer discovery and authenticated peer-management routes are not implemented.

Local Windows functional runs do not replace these checks. Generate fresh evidence for each candidate binary. A p99 improvement of 30% is not a development or release requirement.
