# CoreDNS AXFR 主备同步方案

基于 CoreDNS 原生 AXFR/IXFR 协议（RFC 1996 / RFC 5936）实现的主备 DNS 同步，**完全不需要 rsync**。

## 文档

- [01-操作手册.md](01-操作手册.md) —— 部署服务、配置防火墙、故障排查
- [02-记录管理使用文档.md](02-记录管理使用文档.md) —— 日常怎么增删改 DNS 记录
- [03-测试记录.md](03-测试记录.md) —— 实测日志、关键时间线、踩过的坑
- [04-dns-edit脚本.md](04-dns-edit脚本.md) —— `dns-edit` 辅助脚本的源码和说明

## 脚本

- [dns-edit.sh](dns-edit.sh) —— `dns-edit` 源代码
- [dns-edit](dns-edit) —— 打包好的可执行文件（部署时直接复制这个）

## 部署架构

```
master (10.200.101.200)  --[NOTIFY (UDP/53)]-->  slave (10.200.101.201)
        |                                                |
        |---[AXFR (TCP/53)]------ slave 拉取 zone ------|
```

master 用 `file` 插件加载 zone + `transfer` 插件主动发 NOTIFY；slave 用 `secondary` 插件收 NOTIFY 后自动 AXFR 拉取。整套机制纯 DNS 协议，秒级同步，无 SSH 无 rsync。

## 快速开始

```bash
# 1. 准备
ssh root@10.200.101.200
vi /etc/resolv.conf  # 加 nameserver 223.5.5.5 等

# 2. 部署二进制（如果还没装）
# 详见 01-操作手册.md 4.0 节

# 3. 复制 dns-edit 脚本
scp dns-edit root@10.200.101.200:/root/scripts/dns-edit
ssh root@10.200.101.200 chmod +x /root/scripts/dns-edit

# 4. 按手册配置 Corefile、zone 文件、systemd unit
# 详见 01-操作手册.md 4.1 / 4.2 节

# 5. 添加记录
/root/scripts/dns-edit /etc/coredns/db.example.lab add "newapp IN A 10.200.101.100"
```
