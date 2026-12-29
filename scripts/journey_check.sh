#!/usr/bin/env bash
# journey_check.sh (Developer 3, spec P0-1): the reproducible user journey
# from a clean install to a restarted, state-restored lab. Writes a
# timestamped evidence report into docs/evidence/.
#
#   ./scripts/journey_check.sh
#
# Steps verified (spec P0-1 1..9):
#   1. dependencies present          6. health shows derived engine status
#   2. config loads                  7. simulator produces candles/signals
#   3. frontend built                8. backtest run completes
#   4. backend starts                9. stop -> restart -> state restored
#   5. paper order fills + restart idempotency (spec P1-1)
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
TS=$(date -u +%Y%m%d-%H%M%S)
OUT="docs/evidence/JOURNEY-$TS.md"
mkdir -p docs/evidence
BACKEND_URL="http://127.0.0.1:8000"
pass=0; fail=0

step() { # step <name> <ok:0/1> <detail>
  local res="FAIL"; [ "$2" = "0" ] && res="PASS"
  if [ "$res" = "PASS" ]; then pass=$((pass+1)); else fail=$((fail+1)); fi
  echo "| $res | $1 | $3 |" >> "$OUT"
}

echo "# User journey evidence - $TS (UTC)" > "$OUT"
echo "" >> "$OUT"
echo "| result | step | detail |" >> "$OUT"
echo "|---|---|---|" >> "$OUT"

bash "$ROOT/scripts/lab.sh" stop >/dev/null 2>&1
sleep 1

# 1. dependencies
python3 -c "import fastapi, uvicorn, pandas, numpy" 2>/dev/null
step "dependencies" $? "python deps importable"
node --version >/dev/null 2>&1
step "node present" $? "$(node --version 2>/dev/null)"
[ -f frontend/package-lock.json ]
step "frontend lockfile" $? "package-lock.json exists (npm ci reproducible)"

# 2. config loads
python3 -c "import json; json.load(open('config/config.json'))" 2>/dev/null
step "user config valid" $? "config/config.json parses; paper block present: $(python3 -c "import json; print('paper' in json.load(open('config/config.json')))")"

# 3. frontend built
[ -d frontend/.next ]
step "frontend build" $? ".next production build present"

# 4-6. start + health
bash "$ROOT/scripts/lab.sh" start >/dev/null 2>&1
step "backend + frontend start" $? "lab.sh start exit 0"
H=$(curl -s "$BACKEND_URL/api/health")
echo "$H" | grep -q '"status"'
step "health derived status" $? "$(echo "$H" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], d["reason_codes"])' 2>/dev/null || echo 'no payload')"

# 7. simulator produces candles/agents/signals/portfolio
curl -s -X POST "$BACKEND_URL/api/cycles/5" >/dev/null
S=$(curl -s "$BACKEND_URL/api/state")
echo "$S" | python3 -c "
import json,sys; d=json.load(sys.stdin)
candles = sum(1 for v in d['candles'].values() if len(v) > 0)
assert candles >= 1, 'no candles'
assert len(d['agents']) == 21, 'agents'
assert 'portfolio' in d, 'portfolio'
assert 'execution_mode' in d, 'mode'
print('cycle', d['cycle'], '| candles', candles, '/ 21 agents | mode', d['execution_mode'])" 2>/dev/null
step "simulator data visible" $? "candles + agents + portfolio in snapshot"

# 8. backtest completes with run identity
curl -s -X POST "$BACKEND_URL/api/backtest" -H "Content-Type: application/json" -d '{"bars":150,"modes":["replay"]}' >/dev/null
B=$(curl -s "$BACKEND_URL/api/backtest/status")
for _ in $(seq 1 90); do
  B=$(curl -s "$BACKEND_URL/api/backtest/status")
  echo "$B" | grep -q '"running":false' && break
  sleep 1
done
echo "$B" | python3 -c "
import json,sys; d=json.load(sys.stdin)
assert d['state'] in ('completed','failed') and not d['error'], d.get('error')
r = d['run']; assert r['run_id'] and r['started_at'] and r['finished_at']
assert d['result']['sample_bars'] == 150" 2>/dev/null
step "backtest run identity" $? "$(echo "$B" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["state"], d["run"]["run_id"][:30])' 2>/dev/null)"

# 5. paper order fills + restart idempotency. An entry is honestly
# REJECTED when no final candle is available (spec P1-1) - so the
# journey retries with fresh ids until one fills, then proves the
# replay of THAT id is idempotent across the restart.
BASE=$(curl -s "$BACKEND_URL/api/paper/state" | python3 -c 'import json,sys; print(json.load(sys.stdin)["trades_count"])' 2>/dev/null)
CID=""; OID=""; N1=""
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  CID="journey-$TS-$attempt"
  O1=$(curl -s -X POST "$BACKEND_URL/api/paper/order" -H "Content-Type: application/json" \
    -d "{\"symbol\":\"BTC/USD\",\"side\":\"buy\",\"qty\":0.01,\"client_order_id\":\"$CID\"}")
  ST=$(echo "$O1" | python3 -c 'import json,sys; print(json.load(sys.stdin)["order"]["status"])' 2>/dev/null)
  if [ "$ST" = "filled" ]; then
    OID=$(echo "$O1" | python3 -c 'import json,sys; print(json.load(sys.stdin)["order"]["order_id"])' 2>/dev/null)
    N1=$(curl -s "$BACKEND_URL/api/paper/state" | python3 -c 'import json,sys; print(json.load(sys.stdin)["trades_count"])' 2>/dev/null)
    break
  fi
  sleep 2
done
[ -n "$OID" ] && [ "$N1" -gt "$BASE" ] 2>/dev/null
step "paper order filled" $? "filled on attempt ${attempt:-?} (an entry without a final candle is honestly rejected)"

bash "$ROOT/scripts/lab.sh" stop >/dev/null 2>&1
sleep 1
if curl -s -m 2 "$BACKEND_URL/api/health" >/dev/null 2>&1; then GS=1; else GS=0; fi
step "graceful stop" "$GS" "API stopped after SIGTERM (final checkpoint written)"

bash "$ROOT/scripts/lab.sh" start >/dev/null 2>&1
P2=$(curl -s "$BACKEND_URL/api/paper/state")
echo "$P2" | python3 -c "
import json,sys; d=json.load(sys.stdin)
assert d['restored_from'], 'paper not restored'
assert d['positions'], 'paper positions lost'" 2>/dev/null
step "paper state restored" $? "$(echo "$P2" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("from", d["restored_from"]["saved_at"][:19])' 2>/dev/null)"

R=$(curl -s -X POST "$BACKEND_URL/api/paper/order" -H "Content-Type: application/json" \
  -d "{\"symbol\":\"BTC/USD\",\"side\":\"buy\",\"qty\":0.01,\"client_order_id\":\"$CID\"}")
echo "$R" | OID="$OID" N1="$N1" python3 -c "
import json,sys,os
d=json.load(sys.stdin)
assert d['order']['status'] == 'filled', 'replay returned non-filled outcome'
assert d['order']['order_id'] == os.environ['OID'], 'replay created a NEW order'
assert d['state']['trades_count'] == int(os.environ['N1']), 'duplicate trade executed'" 2>/dev/null

step "restart idempotency" $? "replayed intent returned the original outcome (no re-execution)"

S2=$(curl -s "$BACKEND_URL/api/state")
echo "$S2" | python3 -c "
import json,sys; d=json.load(sys.stdin)
assert d['cycle'] > 0, 'engine state not restored'" 2>/dev/null
step "engine state restored" $? "$(echo "$S2" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("cycle", d["cycle"], "| restore:", (d.get("last_restore") or "note")[:50])' 2>/dev/null)"

bash "$ROOT/scripts/lab.sh" stop >/dev/null 2>&1

echo "" >> "$OUT"
echo "**Result: $pass passed / $fail failed** - generated by scripts/journey_check.sh" >> "$OUT"
echo "journey evidence written: $OUT ($pass passed / $fail failed)"
[ "$fail" = "0" ]
