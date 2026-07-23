# dns-edit 脚本（Corefile 自动发现版）

> **实现语言：Python 3。** `dns-edit.sh` 只是为兼容旧部署文件名保留的副本，内容同样是 Python 3，不是 Bash/Shell 脚本。
>
> `dns-edit` 只安装在 CoreDNS Master 上。运维人员不再需要知道 zone 文件路径、记录应该写在哪个 `$ORIGIN` 块，也不需要手工修改 SOA serial。

## 一、设计目标

新接口只需要完整域名和 IP：

```bash
dns-edit add app.example.com 10.1.2.3
dns-edit add "app.example.com 10.1.2.3"
```

脚本自动完成：

1. 读取 `/etc/coredns/Corefile`；
2. 展开文件型 `import`、通配符 import 和命名 snippet，找出所有 `file <zone-file> [zones...]` 配置；
3. 根据完整域名执行最长后缀匹配，选择最具体的 zone；
4. 在 zone 文件中定位对应 SOA zone 块；
5. 生成合法的绝对域名 A/AAAA 记录；
6. 只增加目标 zone 的 SOA serial；
7. 用 `named-checkzone` 做语法校验（系统存在该命令时）；
8. 原子写入、保留一个 `.bak` 备份并 reload CoreDNS。

## 二、依赖

Master 需要：

- Python 3（只使用标准库）；
- CoreDNS；
- 推荐安装 `named-checkzone`；
- 推荐安装 `dig`，用于 reload 后检查本地 SOA。

测试环境 `10.200.101.200` 已确认有 Python 3.7.9、`named-checkzone`、`dig` 和 systemd。

## 三、安装

脚本只安装在 Master。推荐先复制到临时目录，再用 `install` 设置归属、权限并放入 PATH：

```bash
scp dns-edit root@10.200.101.200:/tmp/dns-edit
ssh root@10.200.101.200 'install -o root -g root -m 0755 /tmp/dns-edit /usr/local/bin/dns-edit && rm -f /tmp/dns-edit'
```

生产环境如果已经在目标机上取得脚本，也可以直接执行：

```bash
install -o root -g root -m 0755 dns-edit /usr/local/bin/dns-edit
```

安装后先查看脚本发现的 zone：

```bash
dns-edit list
```

实际测试环境应显示类似：

```text
Corefile: /etc/coredns/Corefile
- csindex. -> /etc/coredns/records.db
```

## 四、日常操作

> 命令的第一个参数必须是 `add`、`del` 或 `list`；可选参数写在 action 后面，例如 `dns-edit list --corefile /opt/coredns/Corefile`。

### 4.1 查看自动发现结果

```bash
dns-edit list
```

输出示例：

```text
Corefile: /etc/coredns/Corefile
- csindex. -> /etc/coredns/records.db
```

### 4.2 添加 A 记录

```bash
dns-edit add newapp.csindex 10.200.101.100
```

以下写法等价：

```bash
dns-edit add "newapp.csindex 10.200.101.100"
```

### 4.3 添加 AAAA 记录

脚本根据 IP 版本自动判断记录类型：

```bash
dns-edit add newapp.csindex 2001:db8::100
```

新接口当前只根据 IP 生成 A/AAAA 记录。CNAME、MX、TXT 等复杂 RR 类型请手工编辑，或使用第八节的历史兼容接口。

### 4.4 删除指定记录（高危操作）

删除默认需要在终端内二次确认：

```bash
dns-edit del newapp.csindex 10.200.101.100
# 显示待删除记录后提示：确认删除以上记录？[y/N]
```

只有输入 `y` 或 `yes` 才会继续；直接回车、输入其他内容或非交互执行都会取消，文件和 serial 均不会改变。

### 4.5 删除某个域名下全部 A/AAAA 记录（更高风险）

批量删除要求重新输入完整 FQDN 确认：

```bash
dns-edit del newapp.csindex
# 按提示重新输入 newapp.csindex 确认
```

自动化场景必须显式使用 `--yes`（建议脚本外层自行记录审批单/工单号）：

```bash
dns-edit del newapp.csindex 10.200.101.100 --yes
dns-edit del newapp.csindex --yes
```

`--yes` 是删除操作的高风险开关，不影响添加操作；不建议给普通人工命令设置别名或默认带上。

### 4.6 修改 IP

修改仍采用先删后加，删除阶段会触发确认：

```bash
dns-edit del api.csindex 10.200.101.201
dns-edit add api.csindex 10.200.101.250
```

### 4.7 预演

预演只显示将要修改的 zone、文件、记录和 serial，不写文件、不生成备份、不 reload：

```bash
dns-edit add test.csindex 10.200.101.123 --dry-run
dns-edit del newapp.csindex 10.200.101.100 --dry-run
```

预演删除不会要求交互确认，因为不会落盘；正式删除仍必须确认或显式使用 `--yes`。

正常执行时会依次输出类似信息：

```text
[PLAN] zone=csindex. file=/etc/coredns/records.db action=add ... serial <旧> -> <新>
[CHECK] zone 语法校验通过
[OK] systemctl reload coredns 成功
[OK] 本地 SOA serial 已确认为 <新>
[INFO] transfer targets: 10.200.101.201；请检查这些节点的 serial 是否为 <新>
```

## 五、自动匹配规则

假设 Corefile 同时加载：

```text
example.com.
dev.example.com.
```

执行：

```bash
dns-edit add api.dev.example.com 10.1.2.3
```

脚本会选择更具体的 `dev.example.com.`，而不是 `example.com.`。

如果同一个 zone 被配置到两个不同文件，脚本会报“同时匹配多个等长 zone”，拒绝猜测和写入。

同一个文件中包含多个 `$ORIGIN`/SOA zone 块时，脚本只在目标块中增加记录并只修改该块的 serial。

## 六、安全机制

| 机制 | 行为 |
| --- | --- |
| FQDN 校验 | 必须提供完整域名 |
| IP 校验 | 使用标准库校验 IPv4/IPv6 |
| 重复检查 | 完全相同的记录不会重复添加 |
| 删除检查 | 找不到记录时不修改 serial |
| 删除确认 | 指定 IP 删除需 `y/yes`；批量删除需再次输入完整 FQDN；非交互默认拒绝 |
| zone 匹配 | 使用最长域名后缀，歧义时拒绝写入 |
| 文件锁 | 同一 zone 文件同时只允许一个编辑任务 |
| 语法检查 | 写入前运行 `named-checkzone`（如果存在） |
| 原子写入 | 临时文件校验成功后再替换原文件 |
| 备份 | 默认保存 `<zone-file>.bak` |
| reload | 优先执行 `systemctl reload coredns` |

## 七、可选参数

```text
--corefile PATH   指定 Corefile，默认 /etc/coredns/Corefile
--dry-run         仅预演，不写入、不 reload
--no-reload       写入后不 reload
--no-backup       不生成 .bak 备份

-y, --yes         跳过删除确认，仅用于明确授权的自动化场景
```

也可以用环境变量覆盖默认 Corefile：

```bash
COREDNS_COREFILE=/opt/coredns/Corefile dns-edit list
```

## 八、旧接口兼容

旧方式仍保留，适合需要直接提供完整 zone 记录行的场景：

```bash
dns-edit /etc/coredns/records.db add "newapp IN A 10.200.101.100"
dns-edit /etc/coredns/records.db del "newapp IN A 10.200.101.100"
```

旧接口的限制：

- 必须手工指定 zone 文件；
- 不读取 Corefile，不自动选择多个 zone 文件或同文件中的 zone 块；
- 删除仍会要求确认，自动化需显式加 `--yes`；
- `add` 可以提供完整的旧式记录行，因此可用于 CNAME、MX、TXT 等新接口不直接支持的 RR 类型；
- 新的日常 A/AAAA 操作建议统一使用 `dns-edit add/del <FQDN> <IP>`。

## 九、测试

仓库提供标准库单元测试：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v tests/test_dns_edit.py
```

覆盖：单 zone、多文件最长后缀匹配、同文件多 zone 块、A/AAAA、重复添加、删除确认、`--yes`、无匹配 zone 和歧义配置，共 12 项测试。
