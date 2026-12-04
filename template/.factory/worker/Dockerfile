# 工人的執行層。**這一份是這座工廠自己的，腳手架不碰它。** 範本只是起始值。
#
# 它只裝工人需要的東西：產品技術的執行環境（由基底映像帶）、git、gh、python3、claude，
# 以及驗證站要的瀏覽器（Playwright 與 Chromium）。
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

# 驗證站的瀏覽器。工廠基礎設施，不是產品依賴（腳手架 docs/factory.md 2.2.1），所以裝在映像裡，不進產品的依賴清單。
# 基底沒有 Node 就裝一個：非 Node 技術棧照樣要一個 Node 跑 Playwright。
# 版本讀 factory.json 的 browser.version，由 ci.py build 傳進來。
ARG PLAYWRIGHT_VERSION=1.65.2
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    NODE_PATH=/usr/local/lib/node_modules:/usr/lib/node_modules
RUN if ! command -v npm >/dev/null; then \
      apt-get update && apt-get install -y --no-install-recommends nodejs npm && rm -rf /var/lib/apt/lists/*; \
    fi \
 && npm install -g --no-audit --no-fund "@playwright/test@${PLAYWRIGHT_VERSION}" \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* \
 && chmod -R a+rX "$PLAYWRIGHT_BROWSERS_PATH"

COPY entrypoint.sh /usr/local/bin/fac-entrypoint
COPY stream-view.py /usr/local/bin/fac-stream-view
ENTRYPOINT ["/usr/local/bin/fac-entrypoint"]
