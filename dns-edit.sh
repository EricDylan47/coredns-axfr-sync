#!/usr/bin/env bash
# 用法: dns-edit <zone-file> <add|del> <record-line>
#   add 示例: dns-edit /etc/coredns/db.example.lab add "newapp IN A 10.200.101.100"
#   del 示例: dns-edit /etc/coredns/db.example.lab del "oldapp IN A 10.200.101.50"
set -euo pipefail

ZONE_FILE="${1:?用法: dns-edit <zone-file> <add|del> <record>}"
ACTION="${2:?需要 add 或 del}"
RECORD="${3:?需要记录行，例如: newapp IN A 10.200.101.100}"

# bump serial
CUR=$(grep -oE "[0-9]{10} ; serial" "$ZONE_FILE" | head -1 | awk "{print \$1}")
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
