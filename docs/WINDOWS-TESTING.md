# Windows 原生搭建与测试

本说明面向全新克隆，不依赖仓库外的旧工作树或已存在的测试报告。通用测试范围及未验证边界见 [TESTING.md](TESTING.md)。

## 工具准备

准备 Git、Python 3.10+、Node.js 20+、Bitcoin Core 31.0，以及 Visual Studio 2022 Build Tools 的 x64 C++ 构建工具、Windows SDK 和 Clang/LLVM 组件。从 **Developer PowerShell for VS 2022** 执行，确保 `clang`、MSVC 头文件、CRT 和 Windows SDK 库可用。

```powershell
clang --version
python --version
node --version
git clone https://github.com/it2hub/NonceTake.git
Set-Location NonceTake
New-Item -ItemType Directory -Force artifacts/toolchains | Out-Null
Invoke-WebRequest -Uri https://github.com/anomalyco/blood/releases/download/v0.0.28/blood-0.0.28-windows-x86_64.zip -OutFile artifacts/toolchains/blood-0.0.28.zip
$archiveHash = (Get-FileHash artifacts/toolchains/blood-0.0.28.zip -Algorithm SHA256).Hash.ToLowerInvariant()
if ($archiveHash -ne '096ab95093b94792736121437f43f5eed7a240d14030196c126db79dd1f6aa0b') { throw 'Blood archive checksum mismatch' }
Expand-Archive -LiteralPath artifacts/toolchains/blood-0.0.28.zip -DestinationPath artifacts/toolchains/blood-0.0.28
$BloodExe = (Resolve-Path artifacts/toolchains/blood-0.0.28/bin/blood.exe).Path
$env:BLOOD_STD_STORE = (Resolve-Path artifacts/toolchains/blood-0.0.28/share/blood/std-store).Path
$env:BLOOD_TOOLCHAIN = 'local'
$env:BLOOD_NO_VERDICT_CACHE = '1'
& $BloodExe --version
```

压缩包同时提供匹配标准库。不要删除或更新 `backend/blood/package.lock` 来绕过依赖问题。下载的工具、编译数据库和产物均保存在被 Git 忽略的 `artifacts/`。

## 检查、测试与构建

从仓库根目录执行，每条命令后检查 `$LASTEXITCODE`，非零即停止并处理失败：

```powershell
Push-Location backend/blood
& $BloodExe --db ../../artifacts/check-db check
& $BloodExe --db ../../artifacts/check-db lint
& $BloodExe --db ../../artifacts/test-db test --engine native
& $BloodExe --db ../../artifacts/build-db build --release -o ../../artifacts/noncetake.exe
Pop-Location
python scripts/test-repository-layout.py
python tests/blood-regtest.test.py
python tests/independent-miner.test.py
node --test tests/web.test.mjs
python scripts/smoke-test.py --gateway artifacts/noncetake.exe --output artifacts/windows-smoke-new
```

原生回执位于 `artifacts/test-db/test-runs/`；核对 failed、skipped、refused、cached 和 omitted，而不只看退出码。已有数据库可先用同一 `--db` 执行 `load .`，明确载入磁盘源码。

如已单独安装 actionlint，可执行 `actionlint .github/workflows/ci.yml .github/workflows/docker-publish.yml`。不需要仓库提供工具二进制。

## 真实 Core regtest

独立安装 Bitcoin Core，并按官方校验和验证安装包。以下路径是标准安装位置；按实际安装修改。控制器自行管理隔离 regtest 节点、端口、网关和矿工，无需启动日常节点。

```powershell
$env:BLOOD_EXE = $BloodExe
python scripts/blood-regtest.py --gateway artifacts/noncetake.exe --bitcoind 'C:/Program Files/Bitcoin/daemon/bitcoind.exe' --output artifacts/windows-core-new
```

输出目录必须不存在；每次复验换新目录。检查 `blood-regtest-summary.json` 的 status、caseCounts、sourcesUnchanged、gatewayUnchanged、cleanupCompleted，以及进程退出码、Core 接受区块和链验证证据。日志和回执由开发者在本机生成，不提交到源码仓库。

Windows 的 STOP 停机和文件系统结果不能替代 Linux 的 SIGTERM、目录同步、并发 WAL 和掉电验证。Linux/Docker、服务器、长时间运行及其余未验证范围见 [TESTING.md](TESTING.md#verification-boundaries)。
