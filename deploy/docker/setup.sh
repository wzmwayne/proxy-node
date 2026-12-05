#!/usr/bin/env bash
# 在服务器上准备 ~/dockers/proxy-node 栈目录（从仓库复制脚本/依赖/mihomo 包）
set -euo pipefail
SRC="$(cd "$(dirname "$0")/../.." && pwd)"
DST="${1:-$HOME/dockers/proxy-node}"

mkdir -p "$DST/bin" "$DST/data/output" "$DST/data/web"
cp "$SRC/deploy/docker/Dockerfile" "$DST/"
cp "$SRC/deploy/docker/docker-compose.yml" "$DST/"
cp "$SRC/deploy/docker/loop.sh" "$DST/"
cp "$SRC/deploy/docker/manual.sh" "$DST/"
cp "$SRC/requirements.txt" "$DST/"
rm -rf "$DST/scripts"
cp -r "$SRC/scripts" "$DST/"

# mihomo 包：优先复用已下载的（避免国内直连 GitHub）
for c in "$HOME/mihomo-linux-amd64-v1.19.9.gz" /tmp/mihomo-linux-amd64-v1.19.9.gz "$SRC/bin/mihomo-linux-amd64-v1.19.9.gz"; do
  if [ -f "$c" ]; then cp "$c" "$DST/bin/"; echo "[OK] mihomo: $c"; break; fi
done
[ -f "$DST/bin/mihomo-linux-amd64-v1.19.9.gz" ] || { echo "[FAIL] 缺少 mihomo 包，请放到 $DST/bin/"; exit 1; }

# 首次部署：用仓库已发布的来源文件做种子（跳过 aio/aio-all）
if [ ! -f "$DST/data/output/anaer/clash.yaml" ]; then
  for d in "$SRC"/output/*/; do
    name="$(basename "$d")"
    case "$name" in aio|aio-all) continue;; esac
    cp -r "$d" "$DST/data/output/"
  done
  echo "[OK] 已种子化 data/output"
fi
echo "[OK] 栈目录就绪: $DST"
echo "下一步: cd $DST && docker compose build && docker compose run --rm proxy-node"
