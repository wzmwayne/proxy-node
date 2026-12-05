#!/bin/sh
# 手动测试档：合并全部来源节点 -> 起 mihomo -> 暴露 7890(代理) / 9090(控制台)
# 仅监听容器内 0.0.0.0，由 compose 映射到宿主机 127.0.0.1（只绑回环）
set -eu
cd /app

INPUTS=$(find output -mindepth 2 -maxdepth 2 -name clash.yaml ! -path 'output/aio/*' ! -path 'output/aio-all/*' | sort | tr '\n' ' ')

echo "[manual] 先做一轮可达性筛选(只保留可用节点,避免自动选择落到死节点)..."
python3 scripts/test_nodes.py $INPUTS -o /tmp/manual-clash.yaml \
  --no-speed --chunk-size 600 --concurrency 96 \
  || { echo "[manual] 没有可用节点,回退为全量合并"; python3 scripts/test_nodes.py $INPUTS -o /tmp/manual-clash.yaml --merge-only; }

python3 - <<'PY'
import yaml
p = '/tmp/manual-clash.yaml'
d = yaml.safe_load(open(p, encoding='utf-8'))
d['mixed-port'] = 7890
# 容器内需监听 0.0.0.0，Docker 端口映射才能转发；
# 宿主机只发布到 127.0.0.1（见 compose ports），局域网仍不可达
d['allow-lan'] = True
d['bind-address'] = '*'
d['external-controller'] = '0.0.0.0:9090'
d['log-level'] = 'warning'
# 默认走 url-test 自动选择，避免落到第一个（可能已失效的）节点上
d['rules'] = ['MATCH,♻️ 自动选择']
yaml.safe_dump(d, open(p, 'w', encoding='utf-8'), allow_unicode=True, sort_keys=False)
print('[manual] 节点数:', len(d.get('proxies') or []), '| 分组:', [g['name'] for g in d.get('proxy-groups') or []])
PY

echo "[manual] 启动 mihomo (mixed-port 7890, controller 9090)"
exec "${MIHOMO_BIN:-/usr/local/bin/mihomo}" -d /tmp -f /tmp/manual-clash.yaml
