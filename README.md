# CoreDNS AXFR 主备同步方案

基于 CoreDNS 原生 AXFR/IXFR 协议（RFC 1996 / RFC 5936）实现主备 DNS 同步，**不依赖 rsync 或 SSH 推送 zone 文件**。当前交付版本使用 **CoreDNS 1.14.6**，推荐采用 **一 zone 一可见独立文件** 的管理方式。

## 版本与交付物

- `coredns`：CoreDNS 1.14.6，Linux x86_64 可执行文件；
- `dns-edit`：Python 3 单文件运维脚本，可直接安装到 `/usr/local/bin/dns-edit`；
- `dns-edit.sh`：与 `dns-edit` 内容一致的兼容文件；
- 推荐模式：每个 zone 使用独立的 `db.<zone>` 文件，并在 Master/Slave Corefile 中使用独立 server block。

## 文档

- [01-操作手册.md](01-操作手册.md) —— 部署服务、配置防火墙、故障排查
- [02-记录管理使用文档.md](02-记录管理使用文档.md) —— 日常记录、zone 模块和 `dns-edit list`
- [03-测试记录.md](03-测试记录.md) —— 实测日志、关键时间线、问题复盘
- [04-dns-edit脚本.md](04-dns-edit脚本.md) —— `dns-edit` 命令和实现边界
- [CoreDNS-DNS条目维护操作手册-Ver1.0.docx](CoreDNS-DNS条目维护操作手册-Ver1.0.docx) —— 按正式模板编写的 DNS 条目维护手册
- [CoreDNS主备同步系统安装部署手册-精简版.doc](CoreDNS主备同步系统安装部署手册-精简版.doc) —— 精简版安装部署手册

## 架构

```text
Master 10.200.101.200  -- NOTIFY/UDP 53 -->  Slave 10.200.101.201
        |                                      |
        +----------- AXFR/TCP 53 -------------+
```

Master 使用 `file` + `transfer`，Slave 使用独立 `secondary` server block。当前推荐方案是 **每个 zone 一个可见的独立文件**，避免 CoreDNS 1.14.6 在同一个 `file` 中加载多个 SOA 块时出现 SOA 串区风险：

```text
/etc/coredns/
├── Corefile
└── zones/
    ├── db.example.lab
    ├── db.sse.example.lab
    └── db.other.lab
```

每个文件拥有自己的 `$ORIGIN`、SOA 和 serial。`dns-edit addzone` 会创建文件并自动把对应 `file` 指令加入 Master Corefile。默认仍不改 Slave；如果 Master 与 Slave 可通过 SSH 互通，可显式使用 `--sync-slave` 自动尝试追加 Slave `secondary` block。AXFR/IXFR 的 zone 数据传输仍完全走 DNS 协议，不依赖 SSH。

## `dns-edit` 快速使用

`dns-edit` 是 Python 3 单文件脚本，安装在 Master，默认读取 `/etc/coredns/Corefile`。普通记录操作只需要完整 FQDN 和 IP，脚本会读取 Corefile 中的 zone 映射并按最长后缀匹配目标文件，自动递增 serial、校验、写入并 restart CoreDNS。

```bash
# 安装到 Master
scp dns-edit root@10.200.101.200:/tmp/dns-edit
ssh root@10.200.101.200 'install -o root -g root -m 0755 /tmp/dns-edit /usr/local/bin/dns-edit && rm -f /tmp/dns-edit'

# 列出 zone、文件、serial、主从映射和所有 zone 条目
dns-edit list
# 只查看一个 zone
dns-edit list sse.example.lab
# 指定 Corefile
dns-edit list --corefile /opt/coredns/Corefile

# 日常添加：自动匹配最长 zone 后缀
dns-edit add newapp.example.lab 10.200.101.100
dns-edit add api.sse.example.lab 192.0.2.20 --dry-run

# 删除是高危操作，先 dry-run；正式执行需要终端确认
dns-edit del newapp.example.lab 10.200.101.100 --dry-run
ssh -t root@10.200.101.200 dns-edit del newapp.example.lab 10.200.101.100

# 在 zone 目录中创建可见独立文件，并自动修改 Master Corefile
dns-edit addzone /etc/coredns/zones sse.example.lab --dry-run
dns-edit addzone /etc/coredns/zones sse.example.lab

# SSH 互通时自动尝试增加 Slave secondary；严格模式失败会回滚 Master
dns-edit addzone /etc/coredns/zones new.example.lab --sync-slave
dns-edit addzone /etc/coredns/zones strict.example.lab --require-slave-sync

# 多个可继承模板时，明确指定模板 zone
dns-edit addzone /etc/coredns/zones new.example.lab --template-zone example.lab

# 删除完整 zone 模块：高危确认；--yes 仅供审批后的自动化任务
ssh -t root@10.200.101.200 dns-edit delzone /etc/coredns/zones sse.example.lab
```

### `dns-edit list` 输出内容

直接文件模式会显示：

- Corefile 路径和工作模式；
- zone 及实际文件路径；
- 文件状态；
- SOA serial；
- `bind` 地址和 `transfer { to ... }` 目标；
- zone 文件内的所有逻辑 DNS 条目，包括 SOA、NS、A/AAAA、MX、CNAME、TXT 等脚本可识别的文本记录；
- 使用 `dns-edit list <zone>` 可以只查看一个 zone。

`list` 是配置/文件检查命令，不会主动查询 Master/Slave，也不会报告 AXFR 当前是否已完成。主从实时状态仍使用 `dig` 和 `journalctl -u coredns` 检查。

### 从旧 source/runtime 迁移到直接文件模式

如果当前 Corefile 使用旧的 `records.db` + `.dns-edit-runtime/` 结构，先执行 dry-run：

```bash
dns-edit enabledirect /etc/coredns/zones \
  --corefile /etc/coredns/Corefile --dry-run
```

确认差异后正式迁移：

```bash
dns-edit enabledirect /etc/coredns/zones \
  --corefile /etc/coredns/Corefile
```

迁移会为 source 中的每个 `$ORIGIN` 块创建 `db.<zone>` 文件，保留 serial，更新 Corefile 并删除正在使用的 runtime 文件。原 source 文件保留为迁移备份，不再作为运行时输入。

### 旧模式兼容

旧的 source/runtime 模式仍保留用于迁移和兼容：

```bash
dns-edit enablesource /etc/coredns/records.db --dry-run
dns-edit enablesource /etc/coredns/records.db
```

旧共享文件如果被 CoreDNS 直接加载且包含多个 SOA，应先拆分：

```bash
dns-edit splitzone /etc/coredns/records.db --dry-run
dns-edit splitzone /etc/coredns/records.db
```

复杂历史记录也可以使用兼容接口，但日常 A/AAAA 记录优先使用完整 FQDN 接口：

```bash
dns-edit /etc/coredns/db.example.lab add "newapp IN A 10.200.101.100"
```

## 主从注意事项

- `add`/`del` 会修改 Master 上目标 zone 文件并 restart Master CoreDNS；
- `addzone`/`delzone` 会同时修改 Master Corefile，因此也会 restart Master CoreDNS；`delzone` 会删除独立 zone 文件并默认保留 `.bak`；
- 删除后重建同名 zone 时，`addzone` 会使用 `.bak` 和可查询的 transfer 目标 SOA 计算 serial 下限，避免 Slave 因 serial 倒退保留旧数据；
- `del`、`delzone` 默认需要交互确认，自动化必须显式使用 `--yes` 并经过审批；
- Slave 不会因 AXFR 自动创建或删除新的 `secondary` server block；`addzone` 默认仍需人工同步，但可用 `--sync-slave` 通过 SSH 自动尝试追加并 restart Slave；`delzone` 删除 Slave 模块仍需人工处理；
- 每个 zone 必须保持独立 serial，主从验证应同时检查 SOA owner、serial 和记录查询结果；`--sync-slave` 只负责配置模块，不替代 AXFR/IXFR。

## 自动化测试

在项目根目录执行：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

当前自动化测试共 **36 项**，覆盖普通记录增删、最长 zone 后缀匹配、`addzone`/`delzone`、`enabledirect` 迁移、`dns-edit list`、旧 source/runtime 兼容、高危操作确认、事务回滚，以及 Slave SSH 同步的 dry-run、best-effort 和 strict 回滚路径。
