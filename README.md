# CoreDNS AXFR 主备同步方案

基于 CoreDNS 原生 AXFR/IXFR 协议（RFC 1996 / RFC 5936）实现主备 DNS 同步，**不依赖 rsync 或 SSH 推送 zone 文件**。

## 文档

- [01-操作手册.md](01-操作手册.md) —— 部署服务、配置防火墙、故障排查
- [02-记录管理使用文档.md](02-记录管理使用文档.md) —— 日常记录和 `$ORIGIN` 模块操作
- [03-测试记录.md](03-测试记录.md) —— 实测日志、关键时间线、问题复盘
- [04-dns-edit脚本.md](04-dns-edit脚本.md) —— `dns-edit` 命令和实现边界

## 架构

```text
Master 10.200.101.200  -- NOTIFY/UDP 53 -->  Slave 10.200.101.201
        |                                      |
        +----------- AXFR/TCP 53 -------------+
```

Master 使用 `file` + `transfer`，Slave 使用独立 `secondary` server block。CoreDNS 1.14.6 对一个运行态 `file` 中包含多个独立 `$ORIGIN`/SOA 块存在 SOA 串区风险，因此 CoreDNS **仍然加载每个 zone 的独立运行文件**。

运维侧不需要维护这些运行文件：`dns-edit` 提供一个源文件模式，将多个 `$ORIGIN` 块统一保存在 `/etc/coredns/records.db`，并自动编译到隐藏目录：

```text
/etc/coredns/
├── Corefile                         # 包含 source 标记和运行文件映射
├── records.db                       # 运维唯一维护的源文件
└── .dns-edit-runtime/               # 自动生成，不要手工编辑
    ├── records.csindex.db
    ├── records.sse.csindex.db
    └── records.abc.bcd.db
```

## `dns-edit` 快速使用

`dns-edit` 是 Python 3 脚本，安装在 Master，默认读取 `/etc/coredns/Corefile`。无论源文件中有多少 `$ORIGIN` 块，日常操作只需要完整 FQDN 和 IP；脚本会根据 Corefile 的 zone 映射做最长后缀匹配，并只修改目标源块、递增目标 serial、重新生成运行文件后 restart CoreDNS；如果操作同时修改 Corefile（如 `enablesource`、`addzone`、`delzone`），脚本会自动 restart CoreDNS 以真正重新读取配置。

```bash
# 安装
scp dns-edit root@10.200.101.200:/tmp/dns-edit
ssh root@10.200.101.200 'install -o root -g root -m 0755 /tmp/dns-edit /usr/local/bin/dns-edit && rm -f /tmp/dns-edit'

# 查看当前映射；单源模式会显示 source block 和 runtime 文件
ssh root@10.200.101.200 dns-edit list

# 从当前 CoreDNS 实际加载的独立运行文件生成 records.db；先 dry-run
ssh root@10.200.101.200 dns-edit enablesource /etc/coredns/records.db --dry-run
ssh root@10.200.101.200 dns-edit enablesource /etc/coredns/records.db

# 日常添加：自动匹配最长 zone 后缀
ssh root@10.200.101.200 dns-edit add newapp.csindex 10.200.101.100
ssh root@10.200.101.200 dns-edit add api.sse.csindex 192.0.2.20 --dry-run

# 删除是高危操作，先 dry-run；正式执行需要终端确认
ssh root@10.200.101.200 dns-edit del newapp.csindex 10.200.101.100 --dry-run
ssh -t root@10.200.101.200 dns-edit del newapp.csindex 10.200.101.100

# 新增完整 origin 模块：同步 source、runtime 和 Master Corefile
ssh root@10.200.101.200 dns-edit addzone /etc/coredns/records.db new.csindex --dry-run
ssh root@10.200.101.200 dns-edit addzone /etc/coredns/records.db new.csindex

# 删除完整模块：高危确认；--yes 仅供审批后的自动化任务
ssh -t root@10.200.101.200 dns-edit delzone /etc/coredns/records.db new.csindex
```

### 旧共享文件迁移

如果 CoreDNS 仍直接加载一个包含多个 `$ORIGIN`/SOA 的旧 `records.db`，不要继续让 CoreDNS 共享加载该文件。先执行：

```bash
dns-edit splitzone /etc/coredns/records.db --dry-run
dns-edit splitzone /etc/coredns/records.db
```

确认 Master 和 Slave 都是一 zone 一运行文件后，再执行 `enablesource`，它会从**当前实际加载的运行文件**合并源文件，不会盲信旧的 `records.db`：

```bash
dns-edit enablesource /etc/coredns/records.db --dry-run
dns-edit enablesource /etc/coredns/records.db
```

`addzone`/`delzone` 会同步修改 Master Corefile，并自动 restart Master CoreDNS 使配置生效；Slave 不会因为 AXFR 自动创建新的 `secondary` 配置，新增或删除 zone 后仍需在 Slave 上维护对应的独立 server block 并 restart。普通记录变更也使用 CoreDNS restart，以可靠触发 transfer NOTIFY/AXFR，并会轮询实时 SOA 确认新 serial。记录删除和模块删除默认要求二次确认，生产自动化必须显式使用 `--yes` 并经过审批。

复杂 CNAME、MX、TXT 等记录仍可使用旧接口，但旧接口只适合明确指定单一运行文件的兼容场景；日常 A/AAAA 变更优先使用新接口。
