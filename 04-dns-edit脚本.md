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

脚本默认只在 Master 上运行。Slave 的 zone 数据只通过 AXFR/IXFR 获取；`addzone` 默认仍需手工维护 Slave `secondary` server block，但在 SSH 互通时可显式使用 `--sync-slave` 自动尝试新增配置并 restart Slave。`delzone` 的 Slave 配置删除仍需人工处理。`delzone` 会删除独立文件并默认留下 `.bak`；同名 zone 重建时会综合 `.bak` 与可查询的 Slave SOA，确保新 serial 高于已发现的旧 serial。

## 二、命令总览

```text
dns-edit list [zone] [--corefile PATH]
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

## 三、`dns-edit list`：查看 zone 和 zone 条目

### 3.1 查看全部 zone

```bash
dns-edit list
dns-edit list --corefile /opt/coredns/Corefile
```

直接文件模式示例输出：

```text
Corefile: /etc/coredns/Corefile
Mode: direct-zone-files
- zone: example.lab.
  file: /etc/coredns/zones/db.example.lab
  file_status: ok
  serial: 2026072901
  bind: 10.200.101.200
  transfer_to: 10.200.101.201
  records (4):
    @ IN SOA ns1.example.lab. hostmaster.example.lab. ( 2026072901 3600 1800 604800 300 )
    IN NS ns1.example.lab.
    ns1 IN A 192.0.2.10
    www IN A 192.0.2.20
```

`list` 当前列出：

- Corefile 路径和模式；
- zone 与实际文件路径；
- 文件状态（`ok`、`missing`、`invalid`、`unreadable`）；
- SOA serial；
- `bind` 和 transfer 目标；
- zone 文件内所有逻辑 DNS 条目；
- 条目数量。

`records` 是按 zone 文件原始逻辑记录展示的，包含 SOA、NS 以及 A/AAAA、MX、CNAME、TXT 等记录。多行 SOA 会在输出中折叠为一行，便于人工查看；脚本不会对记录内容做修改。

只查看一个 zone：

```bash
dns-edit list sse.example.lab
dns-edit list sse.example.lab --corefile /opt/coredns/Corefile
```

`list` 不会主动查询 DNS，不会 restart CoreDNS，也不保证 AXFR 已完成；主从实时状态需要使用：

```bash
dig @10.200.101.200 sse.example.lab. SOA +short
dig @10.200.101.201 sse.example.lab. SOA +short
journalctl -u coredns -n 50 --no-pager
```

### 3.2 旧 source/runtime 模式的 list

如果 Corefile 含有：

```text
# dns-edit-source: /etc/coredns/records.db
```

`list` 会从 source 文件展示 zone 条目，并同时显示 runtime 文件路径和状态：

```text
Mode: source-runtime
Source: /etc/coredns/records.db
- zone: sse.example.lab.
  source: /etc/coredns/records.db
  runtime: /etc/coredns/.dns-edit-runtime/records.sse.example.lab.db
  runtime_status: ok
  file_status: ok
  serial: 2026072405
  records (4):
    ...
```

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
8. restart Master CoreDNS，并校验本地 SOA。

删除默认是高危操作：

```bash
dns-edit del api.sse.example.lab 10.200.101.100 --dry-run
ssh -t root@10.200.101.200 dns-edit del api.sse.example.lab 10.200.101.100
```

自动化场景必须明确使用 `--yes`：

```bash
dns-edit del api.sse.example.lab 10.200.101.100 --yes
```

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

删除需要输入完整 zone 确认。自动化必须显式使用：

```bash
dns-edit delzone /etc/coredns/zones sse.example.lab --yes
```

成功后会删除对应 `db.sse.example.lab` 文件和 Master Corefile 中的 zone 映射，并 restart Master CoreDNS。当前自动 SSH 功能只覆盖 `addzone`；Slave 的 `secondary` 配置删除需要人工同步并 restart。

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
- `addzone` 默认只修改 Master；加 `--sync-slave` 后会通过 SSH 读取并尝试修改 Slave Corefile，再按需 restart Slave；
- `del`、`delzone` 默认二次确认；
- 默认保留 `.bak`，可用 `--no-backup` 关闭；
- `--no-reload` 仅适合测试，生产不要跳过 restart。

## 七、参数

```text
--corefile PATH       默认 /etc/coredns/Corefile
--dry-run             只显示计划，不写文件、不 restart
--no-reload           写文件但不 restart（测试用）
--no-backup           不生成 .bak
-y, --yes             跳过删除确认，仅限审批后的自动化
--template-zone ZONE  addzone 目录模式指定模板 zone
--primary-ip IP       addzone 新 zone 的 ns1 地址
--secondary-ip IP     addzone 新 zone 的 ns2/ns3 地址，可重复
--ttl N               addzone 新 zone TTL
--sync-slave          addzone 时按 transfer 目标通过 SSH 尝试同步 Slave Corefile
--require-slave-sync  要求 Slave 同步成功，否则回滚本次 Master addzone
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

当前测试覆盖 36 项：普通记录增删、最长后缀、直接 zone 文件 `addzone/delzone`、`enabledirect` 迁移、`dns-edit list` 的 zone 元数据和条目展示、source/runtime 兼容、高危确认、事务回滚、splitzone、import/snippet、根 server block、历史接口兼容，以及 `--sync-slave` 的 dry-run、写入、重复检测、best-effort 失败和 strict 回滚。
