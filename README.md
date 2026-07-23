# CoreDNS AXFR 主备同步方案

基于 CoreDNS 原生 AXFR/IXFR 协议（RFC 1996 / RFC 5936）实现的主备 DNS 同步，**完全不需要 rsync**。

## 文档

- [01-操作手册.md](01-操作手册.md) —— 部署服务、配置防火墙、故障排查
- [02-记录管理使用文档.md](02-记录管理使用文档.md) —— 日常怎么增删改 DNS 记录
- [03-测试记录.md](03-测试记录.md) —— 实测日志、关键时间线、踩过的坑
- [04-dns-edit脚本.md](04-dns-edit脚本.md) —— `dns-edit` 辅助脚本的源码和说明

## 脚本

- [dns-edit](dns-edit) —— 当前部署脚本，使用 Python 3，可直接复制到 Master
- [dns-edit.sh](dns-edit.sh) —— `dns-edit` 的 Python 3 副本；`.sh` 仅为兼容旧文件名，不是 Bash/Shell 脚本

## 部署架构

```
master (10.200.101.200)  --[NOTIFY (UDP/53)]-->  slave (10.200.101.201)
        |                                                |
        |---[AXFR (TCP/53)]------ slave 拉取 zone ------|
```

Master 用 `file` 插件加载 zone + `transfer` 插件主动发 NOTIFY；Slave 用 `secondary` 插件收 NOTIFY 后自动 AXFR 拉取。整套机制纯 DNS 协议，秒级同步，无 SSH 无 rsync。

## `dns-edit` 快速使用

`dns-edit` 是 Python 3 脚本，只需要安装在 Master；默认读取 `/etc/coredns/Corefile`，根据完整域名自动匹配 zone 文件和 zone 块。当前测试环境为：

- Master：`10.200.101.200`
- Slave：`10.200.101.201`
- Zone：`csindex.`
- Zone 文件：`/etc/coredns/records.db`

```bash
# 1. 复制并安装到 Master（在本地工作目录执行）
scp dns-edit root@10.200.101.200:/tmp/dns-edit
ssh root@10.200.101.200 'install -o root -g root -m 0755 /tmp/dns-edit /usr/local/bin/dns-edit && rm -f /tmp/dns-edit'

# 2. 查看 Corefile 自动发现的 zone
ssh root@10.200.101.200 dns-edit list

# 3. 预演添加（不写文件、不 reload）
ssh root@10.200.101.200 dns-edit add test.csindex 10.200.101.123 --dry-run

# 4. 正式添加 A 记录
ssh root@10.200.101.200 dns-edit add newapp.csindex 10.200.101.100

# 5. 删除是高危操作，默认需要交互确认
ssh -t root@10.200.101.200 dns-edit del newapp.csindex 10.200.101.100
```

> 上面命令均可直接复制执行；如果已经登录 Master，直接运行 `dns-edit list`、`dns-edit add ...` 即可。

删除自动化任务必须经过外部审批并显式使用 `--yes`。新接口根据 IP 自动生成 A/AAAA 记录；CNAME、MX、TXT 等复杂 RR 请参考 [02-记录管理使用文档.md](02-记录管理使用文档.md) 的手工/兼容接口说明。

详细部署和参数说明见 [01-操作手册.md](01-操作手册.md)、[02-记录管理使用文档.md](02-记录管理使用文档.md) 和 [04-dns-edit脚本.md](04-dns-edit脚本.md)。
