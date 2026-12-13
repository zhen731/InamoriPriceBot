#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$DIR/.env"

TOKEN="${1:-}"
ALLOWED="${2:-}"

if [[ -z "$TOKEN" ]]; then
  read -r -p "请输入从 @BotFather 获取的 TELEGRAM_BOT_TOKEN: " TOKEN
fi

TOKEN="$(echo -n "$TOKEN" | tr -d '[:space:]')"
if [[ -z "$TOKEN" ]]; then
  echo "❌ Token 不能为空！"
  exit 1
fi

echo "⏳ 正在向 Telegram API 验证 Token..."
VERIFY_JSON="$(curl -sS -m 10 "https://api.telegram.org/bot${TOKEN}/getMe" || true)"
if ! echo "$VERIFY_JSON" | grep -q '"ok":true'; then
  echo "❌ Token 验证失败，Telegram 返回：$VERIFY_JSON"
  exit 1
fi

BOT_USER="$(python3 -c 'import sys,json; print(json.loads(sys.argv[1])["result"].get("username",""))' "$VERIFY_JSON")"

cat > "$ENV_FILE" <<EOF
TELEGRAM_BOT_TOKEN=${TOKEN}
ALLOWED_CHAT_IDS=${ALLOWED}
DEFAULT_CHECK_INTERVAL_SEC=30
DEFAULT_REPORT_INTERVAL_SEC=0
HTTP_PROXY=
EOF
chmod 600 "$ENV_FILE"

sudo systemctl daemon-reload
sudo systemctl enable --now tg-price-monitor.service
sudo systemctl restart tg-price-monitor.service
sleep 2

if systemctl is-active --quiet tg-price-monitor.service; then
  echo "✅ 机器人已成功启动并设为开机自启！"
  echo "👉 打开 Telegram 访问: https://t.me/${BOT_USER} 发送 /start 即可使用"
else
  echo "⚠️ 服务启动异常，请查看日志: sudo journalctl -u tg-price-monitor -n 50 --no-pager"
  exit 1
fi
