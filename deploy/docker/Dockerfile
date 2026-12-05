# 私人测速栈镜像：遵循 ~/dockers 规范（daocloud 基础镜像 + 清华 PyPI/apt）
FROM docker.m.daocloud.io/library/python:3.12-slim

ARG MIHOMO_SHA=840d0c8f56b2a24e6161f0c0870af2a3cd50662008ae6a071789ae0dc4185cf9

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn \
    MIHOMO_BIN=/usr/local/bin/mihomo \
    PYTHONPATH=/app/scripts

# apt 换清华源（Debian 13 使用 deb822 格式）
RUN if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
      sed -i 's|deb.debian.org|mirrors.tuna.tsinghua.edu.cn|g; s|security.debian.org|mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list.d/debian.sources; \
    else \
      sed -i 's|deb.debian.org|mirrors.tuna.tsinghua.edu.cn|g; s|security.debian.org|mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list; \
    fi \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 内置 mihomo（构建时校验 SHA256），避免运行时联网下载
COPY bin/mihomo-linux-amd64-v1.19.9.gz /tmp/mihomo.gz
RUN echo "${MIHOMO_SHA}  /tmp/mihomo.gz" | sha256sum -c - \
 && gunzip -c /tmp/mihomo.gz > /usr/local/bin/mihomo \
 && chmod +x /usr/local/bin/mihomo \
 && rm -f /tmp/mihomo.gz

COPY scripts /app/scripts
COPY loop.sh /app/loop.sh
COPY manual.sh /app/manual.sh
RUN chmod +x /app/loop.sh /app/manual.sh

ENTRYPOINT ["python3", "scripts/local_test_cn.py"]
