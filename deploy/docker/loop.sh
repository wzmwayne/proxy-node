#!/bin/sh
# 周期运行：每 6 小时跑一轮国内实测（单轮受 docker mem_limit 约束）
set -u
while :; do
  echo "[loop] $(date '+%F %T') 开始"
  python3 scripts/local_test_cn.py \
    --no-fetch --cn-speed \
    --concurrency 96 \
    --speed-concurrency 16 \
    --chunk-size 600 \
    --speed-max-nodes 400 \
    --speed-bytes 4000000 \
    --speed-timeout 5 \
    -o /app/output/aio-cn.yaml
  echo "[loop] $(date '+%F %T') 结束，sleep 6h"
  sleep 21600
done
