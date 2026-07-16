# dns-edit 脚本

> 辅助脚本，封装"自动 bump SOA serial + reload master CoreDNS"，避免操作员漏改 serial 导致 slave 不同步。
> 只装在 master 上。Slave 不需要。

## 安装

```bash
ssh root@10.200.101.200

vi /usr/local/bin/dns-edit
```

输入以下内容（vim 按 `i` 进入编辑模式，`Esc` 后 `:wq` 保存退出）：

```bash
#!/usr/bin/env bash
# 用法: dns-edit <zone-file> <add|del> <record-line>
#   add 示例: dns-edit /etc/coredns/db.example.lab add "newapp IN A 10.200.101.100"
#   del 示例: dns-edit /etc/coredns/db.example.lab del "oldapp IN A 10.200.101.50"
set -euo pipefail

ZONE_FILE="${1:?用法: dns-edit <zone-file> <add|del> <record>}"
ACTION="${2:?需要 add 或 del}"
RECORD="${3:?需要记录行，例如: newapp IN A 10.200.101.100}"

# bump serial
CUR=$(grep -oE '[0-9]{10} ; serial' "$ZONE_FILE" | head -1 | awk '{print $1}')
NEW=$(printf "%010d" $((10#$CUR + 1)))
sed -i "s/${CUR} ; serial/${NEW} ; serial/" "$ZONE_FILE"

if [[ "$ACTION" == "add" ]]; then
    echo "$RECORD" >> "$ZONE_FILE"
elif [[ "$ACTION" == "del" ]]; then
    # 用 | 作为 sed 分隔符，避免 RECORD 里 / 需要转义
    sed -i "\|^${RECORD}$|d" "$ZONE_FILE"
fi

kill -USR1 $(pidof coredns)
echo "[OK] zone 已 reload, slave 应在 5s 内自动同步（serial ${CUR} -> ${NEW}）"
```

保存后赋可执行权限：

```bash
chmod +x /usr/local/bin/dns-edit
```

## 设计说明

| 行为 | 实现 |
| --- | --- |
| 自动 bump SOA serial | `grep` 当前 serial → +1 → `sed -i` 替换 |
| add | 追加到 zone 文件末尾 |
| del | 用 `sed -i` 删整行；用 `\|` 避开 `/` 转义坑 |
| reload master | `kill -USR1 $(pidof coredns)` 触发 CoreDNS `reload` 插件 |
| 不自动同步验证 | 留给调用方用 `dig @slave` 检查（脚本只保证 master 端动作正确） |

## 调用方法（详细用法见 `02-记录管理使用文档.md`）

```bash
# 添加
dns-edit /etc/coredns/db.example.lab add "newapp IN A 10.200.101.100"

# 修改（先删再加）
dns-edit /etc/coredns/db.example.lab del "api IN A 10.200.101.201"
dns-edit /etc/coredns/db.example.lab add "api IN A 10.200.101.250"

# 删除
dns-edit /etc/coredns/db.example.lab del "oldapp IN A 10.200.101.50"
```

## 故障排查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `awk: syntax error` | 旧版本脚本（`awk "{print $1}"` 被 shell 展开） | 重装最新版（已修复） |
| `del` 删不掉 | 记录的空格/TAB 和文件里不一致 | 用 `cat -A` 看 zone 文件空格，对齐后再删 |
| `del` 没生效但没报错 | sed 正则里 RECORD 含特殊字符 | 改用 vim 直接删那行 |
| slave 不同步 | 主脚本和文档不一致 | 看 `01-操作手册.md` 5.1 故障排查 |
