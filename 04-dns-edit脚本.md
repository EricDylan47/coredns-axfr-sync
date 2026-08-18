# dns-edit 脚本（Corefile 感知的 DNS 记录管理）

> **实现语言：Python 3。** `dns-edit.sh` 是同内容副本，`.sh` 仅为兼容旧部署文件名，不是 Bash/Shell 脚本。

## 一、推荐设计：每个 zone 一个可见文件

当前推荐使用直接 zone 文件模式：

```text
/etc/coredns/
├── Corefile
└── zones/
    ├── db.example.lab
    ├── db.sse.example.lab
    └── db.other.lab
```

每个文件只维护一个 `$ORIGIN`/SOA 块，并拥有独立 serial。CoreDNS 通过 Master Corefile 中的独立 `file` 指令加载这些文件，规避 CoreDNS 1.14.6 多 SOA 共享文件可能导致的 SOA 串区。

脚本默认只在 Master 上运行。Slave 的 zone 数据只通过 AXFR/IXFR 获取；`addzone`/`delzone` 默认仍需手工维护 Slave `secondary` server block，但在 SSH 互通时可显式使用 `--sync-slave` 自动尝试新增或删除配置并 restart Slave。`delzone` 会删除独立文件并默认留下 `.bak`；同名 zone 重建时会综合 `.bak` 与可查询的 Slave SOA，确保新 serial 高于已发现的旧 serial。

## 二、命令总览

```text
dns-edit list [zone-or-fqdn] [--details] [--corefile PATH]
dns-edit setcorefile [PATH]
dns-edit setlog [PATH]
dns-edit history [序号] [--corefile PATH]
dns-edit rollback [1-100] [--corefile PATH]
dns-edit add <FQDN> <IP> [--corefile PATH]
dns-edit del <FQDN> [IP] [--corefile PATH]
dns-edit addzone <zone-dir> <zone> [options]
dns-edit delzone <zone-dir> <zone> [options]
dns-edit enabledirect <zone-dir> [options]
```

兼容命令：

```text
dns-edit enablesource <source-file>       # 旧 source/runtime 模式
dns-edit splitzone <zone-file>             # 将共享多 SOA 文件拆成独立文件
dns-edit <zone-file> add|del <record-line> # 历史接口
```

## 三、`dns-edit list`：默认只查看 A/AAAA

```bash
# 所有已加载 zone 的 A/AAAA
dns-edit list
# 精确查看 FQDN
dns-edit list api.sse.example.lab
# 参数是已加载 zone 时，查看该 zone 的全部 A/AAAA
dns-edit list sse.example.lab
```

默认输出示例：

```text
api.sse.example.lab 10.200.101.100
v6.sse.example.lab 2001:db8::100
```

默认不显示 SOA、NS、serial、Corefile、文件路径、bind、transfer、MX/CNAME/TXT 等信息。FQDN 精确过滤不区分大小写，输出的 owner 名保留 zone 文件中的显示大小写。

旧版详细视图仍保留，供排障使用：

```bash
dns-edit list --details
dns-edit list sse.example.lab --details
```

`--details` 显示 Corefile 和模式、zone/文件映射、文件状态、SOA serial、bind、transfer 以及该 zone 的全部逻辑记录。source/runtime 兼容模式下还会显示 source 和 runtime 文件。

`list` 只读取配置文件，不主动查询 DNS、不触发 CoreDNS 服务动作，也不保证 AXFR 已完成。运行态仍使用 `dig` 与 `journalctl` 验证。

## 四、普通记录管理

运维人员不需要知道 zone 文件路径，只提供完整 FQDN 和 IP：

```bash
dns-edit add newapp.example.lab 10.200.101.100
dns-edit add api.sse.example.lab 2001:db8::100
dns-edit del newapp.example.lab 10.200.101.100
```

处理流程：

1. 读取 Corefile、import 文件和 named snippet；
2. 发现所有 zone 与 `file` 映射；
3. 对 FQDN 按最长后缀匹配 zone；
4. 在目标文件中定位唯一 SOA 块；
5. 增加或删除 A/AAAA 记录并递增该文件 serial；
6. 执行 `named-checkzone`（存在时）；
7. 原子写入并保存 `.bak`；
8. reload Master CoreDNS，并校验本地 SOA；
9. 自动查询 transfer 目标的 Slave SOA serial；如果未同步，通过 SSH reload Slave，仍未同步则 restart Slave 后再校验。

普通记录不 restart Master。CoreDNS 1.14.6 在同一进程内 reload 时可以比较旧/new serial 并发出 NOTIFY；直接 restart 会丢失该比较状态，可能导致 Slave 未收到更新通知。SSH 只用于触发 Slave 服务动作，zone 数据仍由 AXFR/IXFR 拉取。

删除默认是高危操作，正式执行时输入 `y` 确认，不需要重复输入完整域名：

```bash
dns-edit del api.sse.example.lab 10.200.101.100 --dry-run
ssh -t root@10.200.101.200 dns-edit del api.sse.example.lab 10.200.101.100
```

自动化场景必须明确使用 `--yes`：

```bash
dns-edit del api.sse.example.lab 10.200.101.100 --yes
```

### 4.1 域名大小写

新增记录写入时保留用户输入的显示大小写：

```bash
dns-edit add abcdE.csindex 10.10.10.10
# zone 文件写入：abcdE.csindex. IN A 10.10.10.10
```

DNS 匹配仍不区分大小写，因此 `abcde.csindex` 会被视为同一名称；重复检测、精确 `list` 和删除都采用大小写不敏感比较。

### 4.2 历史版本、history 与 rollback

每次成功编辑前，脚本会保存本次涉及文件的旧状态。默认保存在 Corefile 同目录的 `.dns-edit-history`，权限为仅创建用户可读写，并自动轮换为最近 100 次。

```bash
dns-edit history         # 按时间倒序列出历史，序号 1 为最近一次
dns-edit history 3       # 查看第 3 条历史的时间、操作内容、完整命令和涉及文件
dns-edit rollback        # 恢复最近一次修改
dns-edit rollback 3      # 连续撤销最近 3 次修改
dns-edit rollback 2 --yes
```

`rollback` 默认要求输入 `y`，参数范围为 `1-100`。历史版本只保存在 Master，不备份或直接恢复 Slave zone 数据。恢复普通记录时，脚本会将 serial 提升到高于回滚前及可查询 Slave serial，reload Master 后自动检查 Slave；如漏收 NOTIFY，则 SSH reload Slave，仍未同步再 restart Slave。包含 Corefile 的结构型历史会 restart Master。成功后移除已经消费的历史条目；它不会自动撤销 Slave SSH 配置。测试时可加 `--no-reload`，历史目录可通过 `DNS_EDIT_HISTORY_DIR` 环境变量临时覆盖。

成功的 `rollback` 也会写入审计日志，记录回退次数和使用的 Corefile。

### 4.3 默认 Corefile 配置

```bash
dns-edit setcorefile /opt/coredns/Corefile
dns-edit setcorefile
```

配置默认写入 `/etc/dns-edit.conf`。路径优先级：

1. 本次命令 `--corefile PATH`；
2. 环境变量 `COREDNS_COREFILE`；
3. `dns-edit setcorefile` 保存的路径；
4. 内置 `/etc/coredns/Corefile`。

`setcorefile` 会先检查文件存在并可被脚本解析，再原子写入配置；已有配置默认保留 `.bak`。环境变量 `DNS_EDIT_CONFIG` 可在测试或特殊部署中修改配置文件位置。

### 4.4 增删审计日志

成功执行 `add`、`del`、`addzone`、`delzone` 及历史接口增删后，追加一条 JSON Lines 日志。默认路径：

```text
/var/log/dns-edit-audit.log
```

可持久修改路径：

```bash
mkdir -p /data/log/coredns
dns-edit setlog /data/log/coredns/dns-edit-audit.log
dns-edit setlog
```

`setlog PATH` 要求父目录已存在，并立即创建或检查目标日志可写；不带 PATH 时只显示当前日志路径。路径优先级：

1. 环境变量 `DNS_EDIT_AUDIT_LOG`；
2. `dns-edit setlog` 在 `/etc/dns-edit.conf` 中保存的 `audit_log`；
3. 内置 `/var/log/dns-edit-audit.log`。

`setlog` 和 `setcorefile` 共用配置文件并保留彼此字段；`DNS_EDIT_CONFIG` 可同时改变该配置文件的位置。字段包括时间（带时区）、主机名、操作人、成功状态、操作类型、FQDN/zone、记录类型和值、Corefile 或 zone 文件。日志使用追加写、文件锁、`fsync`，新文件权限为 `0600`。正式修改前会预检日志可写性；不可写则拒绝修改 DNS 文件。`--dry-run` 不写成功日志。

## 五、增加和删除完整 `$ORIGIN` 模块

这里的“模块”指完整的 `$ORIGIN` + SOA zone。

### 5.1 `addzone`：在 zone 目录中创建独立文件

```bash
dns-edit addzone /etc/coredns/zones sse.example.lab --dry-run
dns-edit addzone /etc/coredns/zones sse.example.lab
```

脚本会：

1. 创建 `/etc/coredns/zones/db.sse.example.lab`；
2. 生成独立 `$ORIGIN`、SOA、NS 和 serial；
3. 从已有 server block 继承 `bind` 与 `transfer { to ... }`；
4. 自动在 Master Corefile 中增加新的 server/file 映射；
5. 校验 Corefile 和 zone 文件；
6. restart Master CoreDNS 并校验新 zone 的实时 SOA。

如果 Corefile 中有多个可能的模板 server block，必须显式指定继承来源：

```bash
dns-edit addzone /etc/coredns/zones new.example.lab \
  --template-zone example.lab
```

也可以显式指定地址：

```bash
dns-edit addzone /etc/coredns/zones new.example.lab \
  --primary-ip 10.200.101.200 \
  --secondary-ip 10.200.101.201
```

SSH 互通时可自动尝试增加 Slave `secondary` block：

```bash
# best-effort：远端失败时 Master 保持成功并输出 WARN
dns-edit addzone /etc/coredns/zones new.example.lab --sync-slave

# strict：远端写入或 restart 失败时回滚 Master 文件/Corefile
dns-edit addzone /etc/coredns/zones new.example.lab --require-slave-sync
```

实现流程为：从 Master `transfer { to ... }` 提取 Slave IP；使用 `BatchMode=yes` SSH 读取远端 Corefile；检查顶层 zone 是否已存在；追加独立 block；远端加锁、原子替换、备份并 restart。远端 restart 失败会恢复旧 Corefile。`--dry-run` 只显示远端差异，`--no-reload` 不重启两端。Slave Corefile 含 `import` 时拒绝自动写入，避免无法检查导入配置中的重复 zone。

如果当前仍是 source/runtime 模式，目录形式的 `addzone` 会拒绝执行，先迁移：

```bash
dns-edit enabledirect /etc/coredns/zones --corefile /etc/coredns/Corefile --dry-run
dns-edit enabledirect /etc/coredns/zones --corefile /etc/coredns/Corefile
```

### 5.2 `delzone`：删除独立文件并修改 Corefile

```bash
dns-edit delzone /etc/coredns/zones sse.example.lab --dry-run
ssh -t root@10.200.101.200 dns-edit delzone /etc/coredns/zones sse.example.lab
```

删除只需输入 `y` 确认。自动化必须显式使用：

```bash
dns-edit delzone /etc/coredns/zones sse.example.lab --yes
```

成功后会删除对应 `db.sse.example.lab` 文件和 Master Corefile 中的 zone 映射，并 restart Master CoreDNS。SSH 互通时可同步删除 Slave 配置：

```bash
# best-effort：Slave 失败时保留 Master 成功并输出 WARN
dns-edit delzone /etc/coredns/zones sse.example.lab \
  --sync-slave --yes

# strict：Slave Corefile 写入或 restart 失败时恢复本次 Master 变更
dns-edit delzone /etc/coredns/zones sse.example.lab \
  --require-slave-sync --yes
```

脚本会删除 Slave Corefile 中对应的独立 `secondary` block，并 restart Slave。SSH 只处理配置和服务动作，不删除或恢复 Slave 的 AXFR 数据文件。

### 5.3 `enabledirect`：从旧 runtime 迁移

```bash
dns-edit enabledirect /etc/coredns/zones \
  --corefile /etc/coredns/Corefile --dry-run
```

正式执行时：

- 从 source 的每个 `$ORIGIN` 块创建 `db.<zone>`；
- 保留每个 zone 的 serial；
- 将 Corefile 的 runtime `file` 指向可见文件；
- 删除活动 runtime 文件；
- 清理 `dns-edit-source` 标记；
- 保留 source 文件作为迁移备份；
- 失败时回滚整个事务。

## 六、兼容和安全边界

- 同一个运行文件包含多个 SOA 时，普通编辑会拒绝，先执行 `splitzone`；
- 同一个 zone 被多个文件加载时拒绝猜测；
- Corefile 只能通过 import/snippet 引入时，涉及写 Corefile 的命令会拒绝；
- `addzone`/`delzone` 默认只修改 Master；加 `--sync-slave` 后会通过 SSH 读取并尝试修改 Slave Corefile，再按需 restart Slave；
- `del`、`delzone` 和 `rollback` 默认都输入 `y` 确认；
- 新增记录保留输入显示大小写，但匹配、查重和删除不区分大小写；
- 正式增删要求审计日志可写，默认 `/var/log/dns-edit-audit.log`；
- 默认保留 `.bak`，可用 `--no-backup` 关闭；
- `--no-reload` 仅适合测试，生产不要跳过 reload/restart；
- root 用户直接执行 `systemctl`；普通用户自动执行 `sudo -n systemctl`，必须预先配置 NOPASSWD，脚本不会交互等待 sudo 密码；
- 普通记录与记录型 rollback 使用 `reload coredns`；`addzone`、`delzone`、`splitzone`、`enabledirect` 与结构型 rollback 使用 `restart coredns`；
- Slave serial 自动校验和漏 NOTIFY 修复使用环境变量 `DNS_EDIT_SSH_USER`、`DNS_EDIT_SSH_PORT`、`DNS_EDIT_SSH_TIMEOUT`、`DNS_EDIT_SLAVE_SERVICE` 覆盖默认 SSH/服务参数。

普通用户最小 sudoers 示例（路径以 `command -v systemctl` 为准）：

```sudoers
dnsops ALL=(root) NOPASSWD: /usr/bin/systemctl reload coredns
dnsops ALL=(root) NOPASSWD: /usr/bin/systemctl restart coredns
```

非 root 的 Slave SSH 用户也需要相同的 reload/restart 权限。

## 七、参数

```text
--corefile PATH       单次覆盖默认 Corefile，优先级最高
setcorefile [PATH]     持久设置或查看默认 Corefile（/etc/dns-edit.conf）
setlog [PATH]          持久设置或查看审计日志路径（同一配置文件）
history [序号]         列出历史或查看指定序号详情，序号 1 为最近一次
rollback [1-100]       恢复最近 N 次编辑，默认 1，最多 100
--details             list 显示旧版完整 zone/SOA/serial/Corefile 详情
--dry-run             只显示计划，不写文件、不 reload/restart
--no-reload           写文件但不 reload/restart（测试用）
--no-backup           不生成 .bak
-y, --yes             跳过删除确认，仅限审批后的自动化
--template-zone ZONE  addzone 目录模式指定模板 zone
--primary-ip IP       addzone 新 zone 的 ns1 地址
--secondary-ip IP     addzone 新 zone 的 ns2/ns3 地址，可重复
--ttl N               addzone 新 zone TTL
--sync-slave          addzone/delzone 时按 transfer 目标通过 SSH 尝试同步 Slave Corefile
--require-slave-sync  要求 Slave 同步成功，否则回滚本次 Master 结构变更
--ssh-user USER       Slave SSH 用户，默认 root
--ssh-port N          Slave SSH 端口，默认 22
--ssh-timeout N       SSH 连接超时秒数，默认 5
--slave-corefile PATH Slave Corefile，默认 /etc/coredns/Corefile
--slave-service NAME  Slave systemd 服务，默认 coredns
```

## 八、历史接口

```bash
dns-edit /etc/coredns/db.example.lab add "newapp IN A 10.200.101.100"
```

历史接口必须手工指定文件，仅用于兼容旧脚本；它不读取 Corefile，也不自动修改多个 zone 文件。日常操作统一使用 `dns-edit add/del <FQDN> <IP>`。

## 九、测试

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

当前测试覆盖 59 项：普通记录增删、域名大小写保留和大小写不敏感匹配、持久 Corefile 与审计日志路径配置、配置字段互相保留、JSON 审计、精简/详细 list、最长后缀、直接 zone 文件 `addzone/delzone`、最近一百次历史、history 查看与 rollback、`enabledirect` 迁移、source/runtime 兼容、高危确认、事务回滚、splitzone、import/snippet、根 server block、历史接口兼容，以及 Slave serial 自动检查、漏 NOTIFY 后 SSH reload、restart fallback、SSH stdin 隔离、`delzone` Slave 配置同步和 strict 回滚。
