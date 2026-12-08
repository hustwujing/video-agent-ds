FROM docker.m.daocloud.io/library/python:3.13-slim-bookworm@sha256:413041be39649714885528a06586416279db85744b6dcdf290af0ae557d782f6

ARG DEBIAN_MIRROR=https://mirrors.aliyun.com
RUN sed -i -e "s|http://deb.debian.org/debian|${DEBIAN_MIRROR}/debian|g" \
      /etc/apt/sources.list.d/debian.sources && \
    apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg fontconfig fonts-noto-cjk tini && \
    fc-cache -f && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --gid 10001 updream && \
    useradd --uid 10001 --gid 10001 --home-dir /workspace --no-create-home \
      --shell /bin/bash updream && \
    install -d -o 10001 -g 10001 -m 0755 /workspace && \
    install -d -o 10001 -g 10001 -m 0700 /workspace/edit

COPY edit_kit.py remote_worker.py /opt/updream-edit/
RUN chmod -R a+rX /opt/updream-edit
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /workspace
USER 10001:10001
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sleep", "infinity"]
