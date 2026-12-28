# 观澜用户指南 / GuānLán User Guide

面向**使用者**的操作指南（安装、上手、各命令与可选宿主）。设计与实现规格见仓库根的 [`docs/DESIGN.md`](../DESIGN.md) 与各 `P*.md` 相位文档——那是写给开发的，本目录是写给用户的。

> 中文为权威源，English follows the Chinese. 命令签名 / 退出码若变更，请**先改中文、再同步英文**；两边文件名一一镜像（缺翻译一眼可见）。

---

## 中文

1. [安装](zh/01-安装.md) — 含模型配置与升级
2. [快速上手](zh/02-快速上手.md)
3. [CLI 命令](zh/03-cli-命令.md) — `init` / `ingest` / `query` / `check`
4. [维护：体检与图谱](zh/04-维护-体检-图谱.md) — `health` / `lint` / `graph` / `reindex` / `heal` / `audit` / `remove` / `trash` / `gc` / `repair`
5. [Web 宿主](zh/05-web-宿主.md) — `guanlan web`（含 `--reader`）
6. [MCP 宿主](zh/06-mcp-宿主.md) — `guanlan mcp`
7. [多格式转换](zh/07-多格式转换.md) — `guanlan convert`
8. [IM 宿主（微信 / 飞书）](zh/08-im-宿主.md) — `guanlan im` / `im-login` / `im-identify`
9. [Linux 部署与备份恢复](zh/09-linux-部署.md) — systemd 常驻 MCP、停写备份、恢复与续跑
10. [Windows 安装与使用](zh/10-windows-安装.md) — PowerShell + uv、路径与编码、升级、常见问题
11. [外部应用接入](zh/11-外部应用接入.md) — 用 `guanlan import` 提交文件、查结果、续跑

## English

1. [Installation](en/01-installation.md) — incl. model setup and upgrades
2. [Quickstart](en/02-quickstart.md)
3. [CLI commands](en/03-cli-commands.md) — `init` / `ingest` / `query` / `check`
4. [Maintenance](en/04-maintenance.md) — `health` / `lint` / `graph` / `reindex` / `heal` / `audit` / `remove` / `trash` / `gc` / `repair`
5. [Web host](en/05-web-host.md) — `guanlan web` (incl. `--reader`)
6. [MCP host](en/06-mcp-host.md) — `guanlan mcp`
7. [Convert](en/07-convert.md) — `guanlan convert`
8. [IM host (WeChat / Feishu)](en/08-im-host.md) — `guanlan im` / `im-login` / `im-identify`
9. [Linux deployment, backup and restore](en/09-linux-deployment.md) — MCP under systemd, backup, restore and resume
10. [Windows](en/10-windows-installation.md) — PowerShell + uv, paths and encoding, upgrade, troubleshooting
11. [Integrating an application](en/11-app-integration.md) — submit files, read results and resume with `guanlan import`
