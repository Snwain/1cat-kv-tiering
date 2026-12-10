# onecat-kv-watchdog（中文）

一个零依赖的小守护进程，把 **OneCat Studio 的磁盘 KV 缓存层**守在水位线以内，
并附带结构化遥测日志，方便你真正把它调好。

[English](README.md)

## 要解决的问题

OneCat Studio 的 KV 缓存分三级：**显存 → 内存 → 磁盘**。如果磁盘层放在
「快但小」的介质上（比如 2×16 GB  Intel 傲腾 PMem 组的 RAID-0），一个上下文
很长的活跃会话**几分钟**就能把盘写满。没人看着的话，缓存层涨到 100%，引擎
写缓存时就开始卡顿甚至报错。

在参考部署上（Qwen4-35B-A3B-NVFP4，4×V100），磁盘层把首 token 延迟从 ~1.1 s
压到 ~0.35 s，缓存命中约 98.7%。守住这一层，就是这个看门狗的全部意义。

## 它做什么

`kv-pool-watchdog.py` 盯着磁盘缓存目录。用量越过**高水位**（默认 **80%**）时，
按 `atime` 从最旧开始删缓存块，一直删到用量回落到**低水位**（默认 **60%**）。

- **事件驱动**——对缓存树挂 `inotify`，每次创建/移动/删除都立刻触发检查；
  30 秒心跳兜底。
- **删除是安全的**——这些都是纯缓存块，引擎对被删内容会自动重算：损失的只是
  一次 re-prefill，永远不影响正确性。
- **演练模式**——`DRY_RUN=1` 只预览会删什么，一个字节都不动。
- **零依赖**——只用 Python 3 标准库（inotify 走 `ctypes`，不装任何 pip 包），
  Python 3.8+ 即可。

## 遥测日志

每个动作都以一行 JSON 记进 `/var/log/kv-pool-watchdog.jsonl`：

| 事件 | 何时 | 你能看出什么 |
|---|---|---|
| `startup` | 服务启动 | 配置回显、进程号 |
| `snapshot` | 每 5 分钟 | 用量 %、已用 GB、文件数、回涨速度（GB/h）、多久后会再撞高水位 |
| `eviction` | 每轮驱逐 | 驱逐前后水位、删了几个/几 GB、**被删文件的年龄分布**、距上轮驱逐的回涨周期、写入速度、累计计数 |

一条命令汇总全部：

```bash
kv-pool-watchdog.py --report
```

它会打印当前水位、平均回涨速度、完整驱逐历史、平均回涨周期，以及一个
**空转判定**——也就是你有没有在扫「一小时内刚写进来」的缓存
（见 [docs/tuning.md](docs/tuning.md)）。

逐字段 schema：[docs/telemetry.md](docs/telemetry.md)。

## 安装

OneCat Studio 默认布局（磁盘层在 `/mnt/nvme-kv`，缓存根在
`/mnt/nvme-kv/kv-1cat`）：

```bash
sudo ./install.sh
```

用环境变量覆盖：

```bash
sudo MOUNT=/data/kv KV_ROOT=/data/kv/kv-1cat HIGH_PCT=85 LOW_PCT=65 ./install.sh
```

前置条件：root、Python 3.8+、systemd，以及 OneCat Studio 已把被监视目录配成
它的磁盘 KV 层。

`uninstall.sh` 会卸掉服务和脚本；日志和遥测保留。

## 配置项

| 环境变量 | 默认 | 含义 |
|---|---|---|
| `MOUNT` | `/mnt/nvme-kv` | 要监视的文件系统（水位按这个 fs 算） |
| `ROOT` | `$MOUNT/kv-1cat` | 被驱逐的缓存根目录 |
| `HIGH_PCT` | `80` | 触发一轮驱逐的用量 % |
| `LOW_PCT` | `60` | 一轮驱逐停下的用量 % |
| `HEARTBEAT` | `30` | 兜底检查间隔（秒） |
| `SNAP_INTERVAL` | `300` | snapshot 记录间隔（秒） |
| `DRY_RUN` | `0` | `1` = 只预览，绝不删 |
| `LOG` | `/var/log/kv-pool-watchdog.log` | 传统可读文本日志 |
| `JLOG` | `/var/log/kv-pool-watchdog.jsonl` | 结构化遥测（JSONL） |
| `STATE_FILE` | `/var/lib/kv-pool-watchdog-state.json` | 累计计数 + 回涨周期记账 |

命令行参数：`--once`（只跑一轮检查，用于测试）、`--report`（分析 JSONL 并
打印调参摘要）。

## 驱逐怎么选牺牲品

1. 遍历 `ROOT`，收集每个常规文件的 `atime` 和大小。
2. 按 `atime` 从旧到新排序。
3. 沿排序表累加将释放的字节，一旦**模拟**用量（分母恒定，这样「已用→可用」
   的移动字节被正确计入）达到 `LOW_PCT` 就停。
4. 按这个顺序删，每删 25 个回读一次真实水位，绝不超删；之后清空目录。

## 许可

MIT —— 见 [LICENSE](LICENSE)。
