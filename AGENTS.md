# rss-feeds-public - AGENTS.md

## 项目定位与边界

- 本仓是公开 RSS 镜像仓库，定时抓取 `sources.json` 中的公开 RSS 2.0 / Atom 订阅源，并将转换后的标准 RSS 2.0 XML 与运行状态写入 `feeds/`（含 `feeds/status.json`），供下游私有 `rss-feeds` 消费。
- **公开仓库红线**：本仓只允许存放公开来源列表、抓取脚本、单测与公开抓取结果。禁止提交 `.env`、私人运行配置、飞书/Telegram/AI 凭据、token 或业务系统标识符。
- 详情见 [`2026-10-21-使用说明.md`](2026-10-21-使用说明.md) 与 [`2026-10-26-订阅兼容与来源调整.md`](2026-10-26-订阅兼容与来源调整.md)。

## 事实源与修改约束

- `sources.json`：活动订阅源列表（事实源）。
- `scripts/fetch_feeds.py`：纯标准库 Python 抓取与 Atom -> RSS 2.0 转换器（无第三方依赖，CI 使用 Python 3.11）。
- `feeds/`：由 GitHub Actions（`.github/workflows/fetch-rss.yml`，每 30 分钟运行）生成的公开镜像与 `status.json`；不要手工改写生成文件，单源失败时必须保留旧文件并在 `status.json` 中显式标记失败。
- `tests/test_fetch_feeds.py`：RSS/Atom 校验与旧文件保护单元测试。

## 验证入口

```bash
make help
make test   # python3 -m unittest discover -s tests -p 'test_*.py'
```

- `make fetch` 会联网抓取全部上游源并改写 `feeds/`，非必要或离线验证时不要运行。
- `CLAUDE.md` 为指向本文件的 symlink，不单独维护重复规则。
