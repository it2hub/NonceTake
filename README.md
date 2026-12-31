# NonceTake

NonceTake is the standalone Blood rewrite of the Solo Pool Bitcoin mining gateway. It contains the Blood gateway, its native module tests, the browser dashboard and the independent Bitcoin Core regtest acceptance runner.

## Repository layout

```text
backend/blood/       Blood gateway and locked Blood dependencies
frontend/web/        dashboard CSS and JavaScript served by the Blood runtime
tests/               browser JavaScript, Python miner and acceptance-controller tests
scripts/             isolated regtest controller and independent byte-decoding oracle
config.umbrel.json   example Umbrel Bitcoin Core configuration
Dockerfile           verified Blood release build and minimal runtime image
docker-compose.yml   local Docker deployment
docker-compose.server.yml
                     pull a verified GHCR image on a Linux server with host bitcoind
docker-compose.umbrel.yml
                     deployment on the Umbrel Docker network
docs/                environment setup, repeatable tests and server instructions
```

## Requirements

- Blood 0.0.28
- Clang and the host C toolchain required for native Blood builds and tests
- Python 3.10 or later for the independent regression and Core acceptance tools
- Bitcoin Core with RPC and `getblocktemplate` for regtest acceptance
- Docker BuildKit for container images

The Blood compiler release archives include the matching standard library and are downloaded with a pinned SHA-256 checksum during the Docker build. Repository source does not include the compiler or its generated database.

## Build and test the Blood gateway

Run these commands from `backend/blood`.

```sh
blood --db ../../artifacts/blood-check check
blood --db ../../artifacts/blood-check lint
blood --db ../../artifacts/blood-tests test --engine native
blood --db ../../artifacts/blood-build build --release -o ../../artifacts/noncetake
```

On systems that do not have the native compiler prerequisites for a test, the VM engine can run pure tests. It will report host-effect tests as refused, so a VM result does not replace the native test run.

## Dashboard tests

Run the dashboard regression tests from the repository root with Node.js.

```sh
node --test tests/web.test.mjs
```

## Configuration

Copy `.env.example` to `.env` for a native run. Set `BITCOIN_RPC_USER` and `BITCOIN_RPC_PASSWORD`, or configure `BITCOIN_RPC_COOKIEFILE`. The default Bitcoin network is mainnet. The dashboard listens on port 3334 and Stratum V1 listens on port 3333.

JSON configuration is available through `NONCETAKE_CONFIG`. The earlier `SOLO_POOL_CONFIG` name remains accepted when the new setting is absent. `NONCETAKE_CONFIG` takes precedence when both are present.

The gateway uses Bitcoin RPC long polling and ordinary validated template refreshes. It has no ZMQ notification endpoint. Legacy ZMQ configuration keys are rejected as unsupported.

## Docker

For a local deployment, copy `.env.example` to `.env`, fill in the Bitcoin RPC settings and start the compose service.

```sh
docker compose up -d --build
docker compose logs -f noncetake
```

The default host bindings are loopback. Set `STRATUM_BIND` and `WEB_BIND` to an address reachable by miners when remote access is needed.

For Umbrel, copy `config.umbrel.json` to `config.json`, set the Core RPC credentials and network endpoints, then make the image reference in `docker-compose.umbrel.yml` match the published NonceTake image.

```sh
docker compose -f docker-compose.umbrel.yml up -d
docker compose -f docker-compose.umbrel.yml logs -f noncetake
```

The Umbrel compose file expects the existing `umbrel_main_network` Docker network. Set `NONCETAKE_IMAGE`, `NONCETAKE_CONFIG_FILE`, `NONCETAKE_STRATUM_BIND`, `NONCETAKE_STRATUM_PORT`, `NONCETAKE_WEB_BIND` and `NONCETAKE_WEB_PORT` in an optional local `.env` file to configure deployment paths, bindings and external ports.

## Real Bitcoin Core regtest

Build the Blood gateway for the host and run the independent controller from the repository root. The controller starts a fresh regtest-only Core instance bound to loopback. It does not target a mainnet node.

```sh
python scripts/blood-regtest.py --gateway artifacts/noncetake --output artifacts/noncetake-regtest-run
```

Set `BITCOIND_PATH` when Bitcoin Core is not available through `PATH`. The controller creates isolated regtest data, wallet, RPC and P2P ports, starts independent miner processes, verifies blocks in the active Core chain and writes a machine-readable receipt.

Start with [TESTING.md](docs/TESTING.md) to install the pinned toolchain and reproduce all checks from a fresh clone. Windows setup is documented in [WINDOWS-TESTING.md](docs/WINDOWS-TESTING.md). Test outputs are generated locally under the ignored `artifacts/` directory.

## GitHub Actions

Both workflows are triggered only by **Run workflow** in GitHub Actions and run independently.

| Workflow | Purpose | Publishes images |
| --- | --- | --- |
| `.github/workflows/ci.yml` — Check and test source | Pinned Blood compiler, check, lint, native tests, repository/Python/dashboard tests | No; repository read permission only |
| `.github/workflows/docker-publish.yml` — Build and publish Docker image | Build the release image, verify HTTP/Stratum in the runtime image and run isolated Linux Bitcoin Core regtest | Yes, after verification and when `publish=true` |

Source CI does not build containers or wait for the image workflow. The image workflow runs its own verification, so it can be started directly without first running CI. The Docker build runs one full native test pass.

The image workflow publishes `ghcr.io/<owner>/<repository>:sha-<first-12-commit-characters>`, and updates `candidate` on main. Its artifact contains test evidence and a `deployment/` directory with the exact image digest, server Compose file, environment template and server instructions. With `publish=false`, it verifies the image without publishing or creating a deployment bundle.

For testers running Docker on an existing Linux bitcoind server, follow [SERVER-TESTING.md](docs/SERVER-TESTING.md). The server Compose file uses host networking, a persistent data volume and the image's non-root user. It supports existing RPC credentials or an explicitly mounted cookie directory.

## Source distribution and verification scope

This repository contains source, test code, locked dependencies, build definitions and setup instructions. Compilers, downloaded tools, caches, binaries, private configuration, logs, development history and acceptance reports are excluded. Each developer should install the documented toolchain and generate fresh results for their checkout.

The gateway provides dashboard APIs, variable difficulty, candidate persistence and recovery, and bounded shutdown. Share charts and session statistics cover the process lifetime; block records persist. Peer discovery and authenticated peer-management routes remain pending.

Windows native tests and isolated Core regtest have been exercised locally. The public source snapshot does not include those machine-specific receipts. GitHub-hosted execution, actual Linux/Docker deployment, POSIX shutdown, Linux durability boundaries, full miner/browser compatibility, and long-duration operation remain to be independently verified; see the explicit limits in [TESTING.md](docs/TESTING.md#verification-boundaries).

The Docker build compiles and tests the native Blood gateway in its build stage, then copies only the executable and runtime files into the application image. The source release does not imply production acceptance. The former p99 30% improvement requirement is not a release condition.

## License

See [LICENSE](LICENSE) and the third-party notices included in the pinned Blood release archive under the MIT license.
