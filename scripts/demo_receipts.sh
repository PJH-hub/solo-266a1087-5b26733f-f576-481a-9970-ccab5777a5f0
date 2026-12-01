#!/usr/bin/env bash
# End-to-end demo for the heartbeat target delivery / receipt workflow.
#
# Talks to a running server (default http://localhost:8000) and walks through:
#   1. operator saves a heartbeat setting through the v2 configurator
#   2. operator queries the delivery view (current target / last confirmed)
#   3. device CLAIMS the current target -> 编号 + enabled + real ms period
#   4. device sends a RECEIPT (ack) for the claimed 编号 -> confirmed
#   5. reconfiguration through BOTH configurators (v1 enabled-only round-trip,
#      v2 period edit, and a revert to an old value) -> fresh 编号 each time
#   6. OUT-OF-ORDER receipts (late old version, newest, duplicate, earlier)
#      and the monotonic confirmation rule
#   7. a receipt for a number the device never claimed -> rejected (404)
#   8. optional restart persistence check (DEMO_RESTART=1 with docker compose)
#
# Usage:
#   ./scripts/demo_receipts.sh
#   BASE_URL=http://127.0.0.1:8000 ./scripts/demo_receipts.sh
#   DEMO_RESTART=1 ./scripts/demo_receipts.sh   # also restart the compose svc
#
# For a fully clean walkthrough against Docker Compose:
#   docker compose down -v && docker compose up --build
#   ./scripts/demo_receipts.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
DEVICE_ID="${DEVICE_ID:-1}"
TMP_ERR="$(mktemp)"
trap 'rm -f "$TMP_ERR"' EXIT

c() { printf '\n\033[1;36m$\033[0m %s\n' "$*"; }
step() { printf '\n\033[1;33m==== %s ====\033[0m\n' "$*"; }
post() { curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' "${@:2}"; }
put()  { curl -sS -X PUT  "$BASE_URL$1" -H 'Content-Type: application/json' "${@:2}"; }
get()  { curl -sS "$BASE_URL$1"; }

# Extract a (possibly dotted) field from a JSON body on stdin.
jp() {
  python3 -c '
import sys, json
key = sys.argv[1]
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
cur = d
for part in key.split("."):
    if isinstance(cur, dict):
        cur = cur.get(part)
    else:
        cur = None
        break
if cur is None:
    print("")
elif isinstance(cur, (dict, list)):
    print(json.dumps(cur, ensure_ascii=False))
else:
    print(cur)
' "$1"
}

step "0. health check"
c "GET /health"
get /health | python3 -m json.tool

# ---------------------------------------------------------------------------
step "1. 值班员通过 v2 配置器保存心跳设置（1500 ms，启用）"
c "GET /api/v2/devices/$DEVICE_ID   # 取当前 revision 做乐观锁"
V2_BEFORE="$(get "/api/v2/devices/$DEVICE_ID")"
echo "$V2_BEFORE" | python3 -m json.tool
REV="$(echo "$V2_BEFORE" | jp revision)"

c "PUT /api/v2/devices/$DEVICE_ID  {revision:$REV, heartbeat_period_ms:1500, enabled:true}"
SAVE1="$(put "/api/v2/devices/$DEVICE_ID" -d "{\"revision\": $REV, \"heartbeat_period_ms\": 1500, \"enabled\": true}")"
echo "$SAVE1" | python3 -m json.tool
T1="$(echo "$SAVE1" | jp target_no)"
echo ">> 本次保存生成当前目标编号 T1=$T1"

# ---------------------------------------------------------------------------
step "2. 保存后值班员先查询：当前目标已有，设备尚未领取/确认"
c "GET /api/devices/$DEVICE_ID/delivery"
get "/api/devices/$DEVICE_ID/delivery" | python3 -m json.tool

# ---------------------------------------------------------------------------
step "3. 设备领取当前目标：拿到编号、启停状态、实际毫秒周期"
c "POST /api/devices/$DEVICE_ID/claim"
CLAIM1="$(post "/api/devices/$DEVICE_ID/claim" -d '{}')"
echo "$CLAIM1" | python3 -m json.tool
C1_NO="$(echo "$CLAIM1" | jp target_no)"
C1_MS="$(echo "$CLAIM1" | jp heartbeat_period_ms)"
C1_ON="$(echo "$CLAIM1" | jp enabled)"
echo ">> 领取结果：编号=$C1_NO 周期=${C1_MS}ms 启用=$C1_ON"

c "重复领取同一目标 -> 沿用原编号 $C1_NO"
post "/api/devices/$DEVICE_ID/claim" -d '{}' | python3 -m json.tool

# ---------------------------------------------------------------------------
step "4. 设备凭本机领过的编号发回执；查询显示当前目标已确认"
c "POST /api/devices/$DEVICE_ID/ack  {target_no:$C1_NO}"
ACK1="$(post "/api/devices/$DEVICE_ID/ack" -d "{\"target_no\": $C1_NO}")"
echo "$ACK1" | python3 -m json.tool

c "GET /api/devices/$DEVICE_ID/delivery"
get "/api/devices/$DEVICE_ID/delivery" | python3 -m json.tool

# ---------------------------------------------------------------------------
step "5. 连续改配：v1 只改启停、v2 改周期、再改回旧值（每次都是新编号）"

c "GET /api/v1/devices/$DEVICE_ID   # 旧配置器看到向上取整的秒数与 revision"
V1_BEFORE="$(get "/api/v1/devices/$DEVICE_ID")"
echo "$V1_BEFORE" | python3 -m json.tool
V1_REV="$(echo "$V1_BEFORE" | jp revision)"
V1_SEC="$(echo "$V1_BEFORE" | jp heartbeat_period)"

c "v1 原样秒数回存、只把启停改为 false（revision 不变，目标仍 +1）"
SAVE2="$(put "/api/v1/devices/$DEVICE_ID" \
  -d "{\"revision\": $V1_REV, \"heartbeat_period\": $V1_SEC, \"enabled\": false}")"
echo "$SAVE2" | python3 -m json.tool
T2="$(echo "$SAVE2" | jp target_no)"
echo ">> v1 只改启停后新目标编号 T2=$T2"
post "/api/devices/$DEVICE_ID/claim" -d '{}' | python3 -m json.tool

c "v2 把周期改为 2500 ms"
V2_REV2="$(get "/api/v2/devices/$DEVICE_ID" | jp revision)"
SAVE3="$(put "/api/v2/devices/$DEVICE_ID" \
  -d "{\"revision\": $V2_REV2, \"heartbeat_period_ms\": 2500, \"enabled\": true}")"
echo "$SAVE3" | python3 -m json.tool
T3="$(echo "$SAVE3" | jp target_no)"
echo ">> v2 改周期后新目标编号 T3=$T3"
post "/api/devices/$DEVICE_ID/claim" -d '{}' | python3 -m json.tool

c "v2 改回早先的 1500 ms 旧值 -> 编号仍然前进（不复用 T1=$T1）"
V2_REV3="$(get "/api/v2/devices/$DEVICE_ID" | jp revision)"
SAVE4="$(put "/api/v2/devices/$DEVICE_ID" \
  -d "{\"revision\": $V2_REV3, \"heartbeat_period_ms\": 1500, \"enabled\": true}")"
echo "$SAVE4" | python3 -m json.tool
T4="$(echo "$SAVE4" | jp target_no)"
echo ">> 改回旧值后新目标编号 T4=$T4（与 T1 同配置、不同编号）"
post "/api/devices/$DEVICE_ID/claim" -d '{}' | python3 -m json.tool

step "5b. 此刻查询：当前目标=$T4，最后确认仍停在 $T1，current_confirmed=false"
c "GET /api/devices/$DEVICE_ID/delivery"
get "/api/devices/$DEVICE_ID/delivery" | python3 -m json.tool

# ---------------------------------------------------------------------------
step "6. 乱序回执：旧目标晚到、最新、重复、更早 —— 确认只按编号先后推进"

c "晚到的旧目标回执 ack T2=$T2（比上次确认的 $T1 新 -> 记为最后确认）"
post "/api/devices/$DEVICE_ID/ack" -d "{\"target_no\": $T2}" | python3 -m json.tool

c "最新目标回执 ack T4=$T4（推进到当前目标）"
post "/api/devices/$DEVICE_ID/ack" -d "{\"version\": $T4}" | python3 -m json.tool

c "重复回执 ack T4=$T4 -> duplicate，确认结果不变"
post "/api/v2/devices/$DEVICE_ID/receipt" -d "{\"target_no\": $T4}" | python3 -m json.tool

c "更早的回执 ack T3=$T3 -> older，确认结果不变"
post "/api/devices/$DEVICE_ID/ack" -d "{\"target_no\": $T3}" | python3 -m json.tool

c "更早的回执 ack T1=$T1 -> older，确认结果不变"
post "/api/devices/$DEVICE_ID/ack" -d "{\"target_no\": $T1}" | python3 -m json.tool

step "6b. 最终查询：当前目标=$T4 且最后确认=$T4，current_confirmed=true"
c "GET /api/devices/$DEVICE_ID/delivery"
get "/api/devices/$DEVICE_ID/delivery" | python3 -m json.tool

# ---------------------------------------------------------------------------
step "7. 非法回执：设备从未领取过的编号 999 -> 404，确认状态不变"
c "POST /api/devices/$DEVICE_ID/ack  {target_no:999}"
HTTP_CODE="$(curl -sS -o "$TMP_ERR" -w '%{http_code}' -X POST \
  "$BASE_URL/api/devices/$DEVICE_ID/ack" -H 'Content-Type: application/json' \
  -d '{"target_no": 999}')"
echo "HTTP $HTTP_CODE"
python3 -m json.tool "$TMP_ERR" || cat "$TMP_ERR"
test "$HTTP_CODE" = "404"

c "再次查询确认最后确认仍是 $T4"
get "/api/devices/$DEVICE_ID/delivery" | python3 -c \
  'import sys,json; d=json.load(sys.stdin); print("last_confirmed_no =", d["last_confirmed_no"], "| current_confirmed =", d["current_confirmed"])'

# ---------------------------------------------------------------------------
if [ "${DEMO_RESTART:-0}" = "1" ]; then
  step "8. 重启持久化：重启服务后仍能处理此前领取的回执"
  COMPOSE="${DOCKER_COMPOSE:-docker compose}"
  c "$COMPOSE restart device-api"
  $COMPOSE restart device-api
  for _ in $(seq 1 20); do
    if curl -sS -m 2 "$BASE_URL/health" >/dev/null 2>&1; then break; fi
    sleep 1
  done
  c "重启后重复回执 ack T4=$T4 -> 200 duplicate（领取记录持久化在 SQLite）"
  post "/api/devices/$DEVICE_ID/ack" -d "{\"target_no\": $T4}" | python3 -m json.tool
  get "/api/devices/$DEVICE_ID/delivery" | python3 -c \
    'import sys,json; d=json.load(sys.stdin); print("after restart: last_confirmed_no =", d["last_confirmed_no"], "| current_confirmed =", d["current_confirmed"])'
fi

step "完成：领取 / 回执 / 查询全流程演示结束"
echo "提示：完整状态见 GET $BASE_URL/api/devices/$DEVICE_ID/delivery"
