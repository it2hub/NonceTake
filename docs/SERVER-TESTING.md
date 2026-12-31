# NonceTake Linux Docker 服务器测试

交付方式：GitHub Actions 在 Linux/amd64 构建并验证镜像，通过后发布到 GHCR。测试人员下载同一次运行的部署包，在已有 bitcoind 的 Linux Docker 服务器上运行。

## 1. 构建并取得部署包

把 NonceTake 仓库推送到 GitHub 后，在 Actions 中选择 **Build and publish Docker image → Run workflow**，保持 `publish=true`。镜像工作流依次执行 Blood check、lint、一轮完整原生测试、发布构建、Python/网页测试、运行镜像冒烟和隔离 Bitcoin Core regtest；前面任何步骤失败都不会执行发布。构建日志和验证回执会在最后上传，失败时也保留已有日志。

`ci.yml` 中的 **Check and test source** 是另一个独立手动入口，只做源码检查和测试，不构建或发布镜像，也不运行真实节点验收。两个工作流互不触发、不互相等待；仅需要镜像时可以直接运行镜像工作流，它会自行完成发布前验证。

成功后，镜像标记为 `ghcr.io/<owner>/<repository>:sha-<提交前12位>`。main 分支还更新 `candidate`。实际部署使用同次运行记录的 digest，避免标签后来变化导致测试对象不同。

下载该运行的 `noncetake-verification-<完整提交>` artifact，解压后进入 `deployment/`。该目录包含：

- `deployment.env`：本次已发布镜像的固定 digest。
- `docker-compose.server.yml`：Linux host 网络和持久化数据卷配置。
- `.env.example`：运行配置模板。
- `SERVER-TESTING.md`：本说明。

若 GHCR package 是私有的，先运行 `docker login ghcr.io`，使用有该 package 读取权限的账号和凭据。`publish=false` 只做验证，不生成可部署镜像或部署包。

## 2. 配置已有 bitcoind

bitcoind 应已完成目标网络同步并启用 RPC，且网关使用的账号能够调用 `getblockchaininfo`、`getblockhash`、`getblocktemplate`、`submitblock` 和 `getblockheader`。保留节点已有的认证策略。host 网络允许容器直接连接宿主机 `127.0.0.1`，不必为了此配置向外开放 RPC。

在 `deployment/` 中准备配置：

```sh
cp .env.example .env
chmod 600 .env
```

编辑 `.env`，至少确认以下值。密码中的 `$` 等字符应按 Compose dotenv 规则使用单引号包住，避免插值。

```dotenv
NETWORK=mainnet
BITCOIN_RPC_URL=http://127.0.0.1
BITCOIN_RPC_PORT=8332
BITCOIN_RPC_USER=your-existing-rpc-user
BITCOIN_RPC_PASSWORD='your-existing-rpc-password'
API_HOST=127.0.0.1
API_PORT=3334
STRATUM_HOST=0.0.0.0
STRATUM_PORT=3333
STRATUM_PUBLIC_URL=stratum+tcp://your-mining-host:3333
BLOCK_SUBMIT_SHUTDOWN_TIMEOUT_MS=20000
```

网络和 RPC 端口须匹配实际节点；testnet/regtest 不能沿用 mainnet 端口。服务启动时验证链名和 genesis。P2P 是可选项，未设置时使用 RPC/longpoll；节点启用对应网络 P2P 监听后，可配置 `BITCOIN_P2P_FAST_PEER=127.0.0.1:8333`。

此 Compose 使用 **Linux host 网络**，监听地址和端口由 `API_HOST/API_PORT`、`STRATUM_HOST/STRATUM_PORT` 决定，`WEB_BIND/STRATUM_BIND` 不参与。默认仪表盘只在服务器 loopback 可见；远程查看可使用 SSH 端口转发。需要直接对局域网开放时设置准确的监听 IP，并按服务器现有访问规则放通相应端口。

`DATABASE_PATH` 和 `BLOCK_SUBMIT_DATA_DIR` 由 Compose 固定到 `/app/DB`。不要为多个独立网关同时复用该数据卷。默认容器 UID 为 `10001`；新建 Docker 数据卷会继承镜像内目录所有权。

### 可选：使用 RPC cookie

设置 `BITCOIN_RPC_COOKIEFILE=/run/bitcoin-rpc/.cookie`，清空用户名和密码，并增加只读目录挂载。应让 bitcoind 的 `rpccookiefile` 写入专用 cookie 目录，再把该目录挂入容器；目录挂载能够看到节点重启后替换的新 cookie。不要只绑定挂载单个 cookie 文件。

例如创建 `docker-compose.cookie.yml`，把宿主路径替换为实际专用目录：

```yaml
services:
  noncetake:
    volumes:
      - type: bind
        source: /absolute/path/to/bitcoin-rpc-cookie-directory
        target: /run/bitcoin-rpc
        read_only: true
```

授予容器 UID `10001` 对该目录的遍历和 cookie 文件的读取权限，并确认 bitcoind 重建 cookie 后权限仍然适用。后续每条 Compose 命令都追加 `-f docker-compose.cookie.yml`。

## 3. 拉取、启动和确认就绪

在同一个 `deployment/` 目录执行：

```sh
docker compose --env-file deployment.env -f docker-compose.server.yml config --quiet
docker compose --env-file deployment.env -f docker-compose.server.yml pull
docker compose --env-file deployment.env -f docker-compose.server.yml up -d --wait --wait-timeout 120
docker compose --env-file deployment.env -f docker-compose.server.yml ps
docker compose --env-file deployment.env -f docker-compose.server.yml logs --tail 100 noncetake
curl --fail http://127.0.0.1:3334/api/health/live
curl --fail http://127.0.0.1:3334/api/health/ready
curl --fail http://127.0.0.1:3334/api/network
```

镜像 healthcheck 检查 HTTP 存活；`up --wait` 成功后仍须确认 `/api/health/ready` 返回 200 和 `ready=true`。Core 不可用、网络错误、IBD 或没有有效模板时 readiness 返回 503。自定义 API 端口后，相应修改 curl 地址。

打开仪表盘，连接 Stratum V1 矿机，用户名填 `<目标网络收款地址>.<worker名称>`，例如一个实际收款地址加 `.rig1`。确认订阅、授权、作业和 share 接收正常，页面能够显示该地址、worker 和 session。算力与 share 图表为本次进程生命周期统计；区块记录持久化。未知的网络算力和确认数显示为不可用。

## 4. 停机、重启和记录结果

```sh
docker compose --env-file deployment.env -f docker-compose.server.yml restart noncetake
curl --retry 10 --retry-delay 1 --retry-connrefused --fail http://127.0.0.1:3334/api/health/ready
docker compose --env-file deployment.env -f docker-compose.server.yml stop noncetake
docker compose --env-file deployment.env -f docker-compose.server.yml up -d --wait --wait-timeout 120
```

Compose 的 45 秒停机窗口覆盖默认 20 秒候选排空期限；若提高 `BLOCK_SUBMIT_SHUTDOWN_TIMEOUT_MS`，同时提高 `stop_grace_period`。退出后已耐久接管的候选和区块统计保留在数据卷，重启按哈希幂等恢复。需要保留测试数据时不要使用 `down -v`。

回传测试使用的完整提交、`deployment.env` 中的镜像 digest、服务器架构与 Docker/Core 版本、网络、启动/重启/停机结果、就绪接口结果及脱敏日志；不要回传 `.env` 或 cookie。普通难度网络没有找到区块不能替代隔离 regtest 的真实区块提交验证。

GitHub 的自动化 regtest 只启动隔离节点。服务器上的持续运行、网络访问、真实矿机兼容性、Linux 耐久边界和长时间故障恢复仍需现场验证。p99 快 30% 已移出开发与放行条件。
