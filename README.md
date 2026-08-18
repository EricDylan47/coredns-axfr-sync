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
- [05-安全组开通方案.md](05-安全组开通方案.md) —— 云上业务区、主备节点、运维和监控端口开通清单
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

每个文件拥有自己的 `$ORIGIN`、SOA 和 serial。`dns-edit addzone` 会创建文件并自动把对应 `file` 指令加入 Master Corefile。默认仍不改 Slave；如果 Master 与 Slave 可通过 SSH 互通，可在 `addzone`/`delzone` 中显式使用 `--sync-slave`，自动增加或删除 Slave 的 `secondary` block。SSH 只用于配置和触发服务动作，zone 数据仍完全通过 AXFR/IXFR 传输。

## `dns-edit` 快速使用

`dns-edit` 是 Python 3 单文件脚本，安装在 Master。默认 Corefile 为 `/etc/coredns/Corefile`，可通过 `dns-edit setcorefile PATH` 持久修改；默认审计日志为 `/var/log/dns-edit-audit.log`，可通过 `dns-edit setlog PATH` 持久修改。普通记录操作只需要完整 FQDN 和 IP，脚本会读取 Corefile 中的 zone 映射并按最长后缀匹配目标文件，自动递增 serial、校验、写入并 reload Master CoreDNS。随后脚本会自动检查 Slave SOA；如果漏收 NOTIFY，会通过 SSH reload Slave，仍未同步时再 restart Slave。

```bash
# 安装到 Master
scp dns-edit root@10.200.101.200:/tmp/dns-edit
ssh root@10.200.101.200 'install -o root -g root -m 0755 /tmp/dns-edit /usr/local/bin/dns-edit && rm -f /tmp/dns-edit'

# 默认只列出所有已配置的 A/AAAA 记录，不显示 SOA/NS/serial 等元数据
dns-edit list
# 精确查看一个 FQDN；也可给 zone 名查看该 zone 下全部 A/AAAA
dns-edit list api.sse.example.lab
dns-edit list sse.example.lab
# 需要排障时显式查看旧版完整详情
dns-edit list --details
# 持久修改默认 Corefile；不带路径时查看当前值
dns-edit setcorefile /opt/coredns/Corefile
dns-edit setcorefile
# 单次命令仍可临时覆盖
dns-edit list --corefile /opt/coredns/Corefile
# 持久修改审计日志路径；不带路径时查看当前值
dns-edit setlog /data/log/coredns/dns-edit-audit.log
dns-edit setlog

# 日常添加：自动匹配最长 zone 后缀；写入时保留输入域名大小写
dns-edit add newApp.example.lab 10.200.101.100
dns-edit add api.sse.example.lab 192.0.2.20 --dry-run

# 删除是高危操作，先 dry-run；正式执行在终端输入 y 确认
dns-edit del newapp.example.lab 10.200.101.100 --dry-run
ssh -t root@10.200.101.200 dns-edit del newapp.example.lab 10.200.101.100

# 查看可回滚历史；序号 1 表示最近一次，指定序号可查看详情
dns-edit history
dns-edit history 3

# 恢复最近一次编辑；也可指定 2-100，表示连续撤销最近 N 次编辑
dns-edit rollback
dns-edit rollback 3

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

# SSH 互通时，同时删除 Slave secondary block
dns-edit delzone /etc/coredns/zones sse.example.lab --sync-slave --yes
```

### `dns-edit list` 输出内容

默认输出只包含配置文件中的 A/AAAA 记录：

```text
api.sse.example.lab 192.0.2.20
v6.example.lab 2001:db8::100
```

- `dns-edit list`：列出全部已加载 zone 的 A/AAAA；
- `dns-edit list <FQDN>`：仅显示该完整域名的 A/AAAA，匹配不区分大小写；
- `dns-edit list <zone>`：显示该 zone 下的全部 A/AAAA；
- `dns-edit list --details`：排障时显示 Corefile、文件、SOA、serial、bind、transfer 和全部逻辑记录。

`list` 不会主动查询 Master/Slave，也不会报告 AXFR 当前是否已完成。主从实时状态仍使用 `dig` 和 `journalctl -u coredns` 检查。

### 历史版本、`history` 与 `rollback`

每次成功执行 `add`、`del`、`addzone`、`delzone` 等本地编辑前，脚本会保存被修改文件的旧状态。默认历史目录为 Corefile 同目录下的 `.dns-edit-history`，只保留最近 **100 次**编辑：

```bash
# 按时间倒序列出历史，序号 1 表示最近一次
dns-edit history
# 查看第 3 条历史的时间、操作内容、完整命令和涉及文件
dns-edit history 3

# 恢复到最近一次修改之前
dns-edit rollback
# 连续撤销最近 3 次修改
dns-edit rollback 3
# 自动化场景跳过 y/N 确认
dns-edit rollback 2 --yes
```

`rollback` 的参数范围为 `1-100`，恢复成功后会将被撤销的历史记录从历史栈中移除。历史只保存在 Master，不备份或直接恢复 Slave zone 数据。普通记录回滚会把 serial 提升到高于回滚前及可查询 Slave serial，reload Master 后由 Slave 自动 AXFR；如果漏收 NOTIFY，脚本会自动 reload/restart Slave。涉及 Corefile 拓扑的结构型回滚仍会 restart Master。历史目录必须对运行用户可写；如需临时指定其他目录，可设置 `DNS_EDIT_HISTORY_DIR`。不要依赖 `rollback` 撤销此前通过 `--sync-slave` 写入的 Slave Corefile。

### 默认 Corefile 和审计日志

```bash
# 写入 /etc/dns-edit.conf，供后续未带 --corefile 的命令使用
dns-edit setcorefile /opt/coredns/Corefile
# 查看当前默认值和配置文件位置
dns-edit setcorefile
# 设置审计日志路径；父目录必须已存在
mkdir -p /data/log/coredns
dns-edit setlog /data/log/coredns/dns-edit-audit.log
# 查看当前日志路径和配置文件位置
dns-edit setlog
# 查看增删审计日志
tail -f /data/log/coredns/dns-edit-audit.log
```

Corefile 路径优先级为：命令行 `--corefile`、环境变量 `COREDNS_COREFILE`、`/etc/dns-edit.conf`、内置默认 `/etc/coredns/Corefile`。审计日志路径优先级为：环境变量 `DNS_EDIT_AUDIT_LOG`、`dns-edit setlog` 保存到 `/etc/dns-edit.conf` 的路径、内置默认 `/var/log/dns-edit-audit.log`。`setcorefile` 与 `setlog` 更新同一个 JSON 配置文件时会保留对方字段。审计日志采用一行一个 JSON，记录时间、主机、操作人、操作类型、FQDN/zone、记录类型和值及 Corefile；`--dry-run` 不记成功审计。日志不可写时，脚本会在修改 DNS 文件前拒绝执行。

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

- `add`/`del` 和普通记录型 `rollback` 会修改 Master zone 文件并 reload Master CoreDNS，以保留旧/new serial 比较状态并触发 NOTIFY；
- 普通记录变更后会自动检查 transfer 目标的 SOA serial；Slave 未同步时自动通过 SSH reload Slave，仍未同步时再 restart Slave；
- `addzone`/`delzone`、`splitzone`、`enabledirect` 和结构型 `rollback` 会修改 Corefile 拓扑，因此 restart Master CoreDNS；`delzone` 会删除独立 zone 文件并默认保留 `.bak`；
- 删除后重建同名 zone 时，`addzone` 会使用 `.bak` 和可查询的 transfer 目标 SOA 计算 serial 下限，避免 Slave 因 serial 倒退保留旧数据；
- `del`/`delzone`/`rollback` 默认都只需输入 `y` 确认；自动化必须显式使用 `--yes` 并经过审批；
- Slave 不会因 AXFR 自动创建或删除 `secondary` server block；`addzone`/`delzone` 默认需人工同步，也可使用 `--sync-slave` 自动同步配置，使用 `--require-slave-sync` 时远端失败会恢复本次 Master 变更；
- `--sync-slave` 只负责 Slave Corefile 结构和服务动作，不传输 zone 文件，也不替代 AXFR/IXFR。

### 普通用户 reload/restart 权限

`dns-edit` 由 root 执行时会直接运行 `systemctl`；由普通用户执行时会自动使用 `sudo -n`，只调用 sudoers 中已经配置的免密命令，不会等待输入密码。普通记录使用 reload，Corefile 结构变化使用 restart，因此两项都要按 `command -v systemctl` 的实际路径放行：

```sudoers
dnsops ALL=(root) NOPASSWD: /usr/bin/systemctl reload coredns
dnsops ALL=(root) NOPASSWD: /usr/bin/systemctl restart coredns
```

Master 操作用户和 SSH 登录 Slave 的用户都应具备相应权限。Slave SSH 用户不是 root 时，也需允许 `reload coredns` 与 `restart coredns`；若服务名通过 `--slave-service` 或 `DNS_EDIT_SLAVE_SERVICE` 修改，还需允许对应服务名。

## 自动化测试

在项目根目录执行：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

当前自动化测试共 **59 项**，覆盖普通记录增删、域名显示大小写保留与大小写不敏感匹配、持久 Corefile 配置、JSON 审计日志、精简/详细 `list`、最长 zone 后缀匹配、`addzone`/`delzone`、最近一百次历史版本、`history` 查看与 `rollback`、`enabledirect` 迁移、旧 source/runtime 兼容、高危操作确认、事务回滚，以及 Slave serial 自动检查、漏 NOTIFY 后 SSH reload、restart fallback、SSH stdin 隔离和 `delzone` Slave 配置同步。
