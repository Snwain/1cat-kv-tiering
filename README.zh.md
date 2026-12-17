# 1cat-kv-tiering（中文）

为 **OneCat Studio（vLLM）** 打造的完整、可移植 **KV 缓存三级体系**：
显存 → 内存 → 磁盘（傲腾 / NVMe / SATA / 硬盘均可），带水位看门狗、结构化
遥测，和一次性移植脚本。

[English](README.md)

> **试验版（v0.3.0-exp，预发布）：KV 复用补丁集。**
> 原版磁盘层基本是「只写不读」——24.7 小时写进去 1187 GB，读回来 40 GB。
> `patches/` 是我们为修这个问题跑的 vLLM 改动（写准入、Mamba 状态级联、
> 给淘汰器看的 pin 清单）和对应的实测数据：
> [docs/experimental-kv-reuse.md](docs/experimental-kv-reuse.md)。
> 最新实测（v12，96 分钟真实流量）：**外部层查找命中 10.6%**，占 prompt token
> 3.2%，写盘从 ~48 GB/h 降到 10 GB/h（傲腾寿命 1.7 年 → 约 8.4 年）。
> **不是正式发布**——它改的是 vLLM 内部实现，只适配切补丁时的那个构建。
> 本 README 其余部分讲的是稳定的那套工具（建池、看门狗、验收），没有变化。

## 要解决的问题

引擎的 KV 缓存分三级：**显存 → 内存 → 磁盘**。显存太小、内存金贵，而手里
往往有一块闲置盘。没有磁盘层，每次重复或长上下文 prompt 都要重新预填充；
有磁盘层但没人管，一个活跃会话几分钟就能把盘写满，缓存写入开始卡顿报错。

这个仓库把整条链路做成一个体系：**建池 → 接层级 → 守住水位 → 验证生效**，
有傲腾或者普通硬盘的机器可以一次性移植过去。

## 实测效果

参考部署：Qwen4-35B-A3B-NVFP4，4×V100，磁盘层 = 4×16 GB Intel 傲腾
（RAID-0，可用 53.6 GB），内存层 32 GiB：

| | 冷（预填充） | 热（命中缓存） |
|---|---|---|
| 首 token 延迟 | ~1.1 s | ~0.35 s |
| 缓存命中 token 占比 | 0% | ~98.7% |

重算一次预填充远比从盘里读回同样的块贵——这就是全部意义。

## 体系结构

```
 prompt ──▶ 前缀匹配 ──▶ 第 1 级：显存     （最快、最小）
                     ──▶ 第 2 级：内存     （--kv-offloading-size，native）
                     ──▶ 第 3 级：磁盘     （TieringOffloadingSpec，fs root_dir）
                               │
                     kv-pool-watchdog：水位驱逐 + 遥测
```

被驱逐的块会自动重算——**驱逐永远不会影响正确性**，损失的只是一次
re-prefill。完整设计见 [docs/architecture.md](docs/architecture.md)。

## 组成部分

| 文件 | 职责 |
|---|---|
| `setup-kv-pool.sh` | 建磁盘层：RAID-0/1 或单盘 → ext4（`relatime,nofail`）→ fstab → mdadm 持久化 → 缓存根目录。拒绝根文件系统链上的设备，要求输入 `YES` 确认 |
| `configure-kv-tiering.py` | 幂等写入引擎 profile 的三个 KV 旗标（内存层 + 磁盘层），自带备份、schema 校验、`--list`、`--restore`、`--dry-run` |
| `kv-pool-watchdog.py` | 零依赖守护进程：inotify + 心跳，80% → 60% 水位按 atime 驱逐 LRU 块，JSONL 遥测，`--report` 空转分析，`--doctor` 全链路自检、可选池健康上报（`NASWATCH_URL`） |
| `install.sh` / `uninstall.sh` | 看门狗 systemd 服务装卸（环境变量旋钮：`MOUNT`、`KV_ROOT`、`HIGH_PCT`、`LOW_PCT` 等） |
| `verify-kv-tier.py` | 冷/热两轮 TTFT + 命中 token 实测，给出 PASS / PARTIAL / FAIL 判定 |
| `patches/` | **试验版**：vLLM tiering 补丁（写准入、状态级联、pin 清单）+ diff + `apply-patches.sh` |
| `tools/kv-reuse-audit.py` | **试验版**：KV 到底被复用了多少（by_source 拆分、外部命中、盘读写量、pin 清单） |
| `docs/` | [体系结构](docs/architecture.md) · [移植指南](docs/porting.md) · [调参](docs/tuning.md) · [遥测 schema](docs/telemetry.md) · **[试验版 KV 复用](docs/experimental-kv-reuse.md)** |

## 快速开始——五条命令移植到你的机器

```bash
# 1. 建池（默认 RAID-0；RAID_LEVEL=1 做镜像；MOUNT=... 换挂载点）
sudo DEVICES=/dev/nvme1n1 ./setup-kv-pool.sh

# 2. 把引擎 profile 接到内存层 + 磁盘层
sudo python3 configure-kv-tiering.py --list
sudo python3 configure-kv-tiering.py --profile-id <ID> --size-gib 32

# 3. 重启引擎（1Cat Studio 界面），日志里确认出现
#    "Creating v1 connector with name: OffloadingConnector"

# 4. 装看门狗
sudo ./install.sh

# 5. 验证层级真的在工作
python3 verify-kv-tier.py
```

前置条件：Linux + systemd、Python 3.8+（全程只用标准库）、OneCat Studio 且
运行时支持 `--kv-offloading-*` 旗标。**什么盘都行**——傲腾最理想，普通 SSD
没问题，机械盘也能用（收益小一些）。细节与排障：[docs/porting.md](docs/porting.md)。

## 安全说明

* `setup-kv-pool.sh` 会**清空你指定的设备**（需要手动输入确认，且拒绝根文件
  系统链上的设备）。池里只有缓存数据。
* `configure-kv-tiering.py` 每次写入前先备份 profile 记录，并用产品自己的
  schema 校验；`--restore` 可回滚。
* 看门狗只删缓存块，引擎对丢失内容自动重算。
* 看门狗从不静默失效——但**写日志不等于通知**。缓存根目录缺失时自动转入
  monitor-only 模式并打显眼 WARN（目录出现后自动恢复驱逐）；盘满且无可驱逐
  块时打明确告警；`--doctor` 校验全链路（挂载 → 根目录 → 引擎 root_dir →
  服务 → 驱逐历史），给出 PASS/FAIL 判定。但**挂载本身掉了**的时候，看门狗
  只打一行 `FATAL` 就退出、systemd 每 5 秒拉起一次，没有人会收到通知——除非
  把 `NASWATCH_URL` 指向监控端点（见 [docs/telemetry.md](docs/telemetry.md)）。
* fstab 里的 `nofail` 保证池子挂了机器照样启动，代价是挂载点会静默退化成
  根文件系统上的一个空目录，引擎会继续往里写 KV 块。防法见
  [docs/porting.md](docs/porting.md) 的「Hardening against a silent mount failure」。
* 不含任何凭据；除非你自己设了 `NASWATCH_URL`，否则不发任何网络请求。

## 许可

MIT —— 见 [LICENSE](LICENSE)。
