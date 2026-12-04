# 工人的執行層。**這一份是這座工廠自己的，腳手架不碰它。** 範本只是起始值。
#
# 它只裝工人需要的東西：產品技術的執行環境（由基底映像帶）、git、gh、python3、claude。
# 沒有廠主的家目錄、沒有 ~/.config/gh、沒有 ~/.ssh。憑證只用環境變數送進來。
#
# BASE_IMAGE 是產品技術的那一半：照 docs/tech-spec.md 選一個 Debian 系的映像。
# 填在 factory.json 的 worker.container.base_image。換技術棧改那一格，不用改這一份。
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends git python3 ca-certificates curl gnupg \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

# claude 的版本跟廠主機器上的一樣。允許清單的行為會隨版本變（腳手架 #14、#28）。
ARG CLAUDE_VERSION
RUN curl -fsSL https://claude.ai/install.sh | bash -s "${CLAUDE_VERSION}" \
 && install -m 755 "$(readlink -f /root/.local/bin/claude)" /usr/local/bin/claude

COPY entrypoint.sh /usr/local/bin/fac-entrypoint
COPY stream-view.py /usr/local/bin/fac-stream-view
ENTRYPOINT ["/usr/local/bin/fac-entrypoint"]
