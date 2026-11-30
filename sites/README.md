# 链接监控台 Sites 版

原生 HTML、CSS 和 JavaScript 前端由 Cloudflare Worker 提供。Worker 同时处理管理员登录、商品与店铺查询和采样 API。D1 数据库保存监控池与历史记录。小红书支持站点采样，闲鱼支持查看历史与手工补录。

## 构建与测试

在本目录使用 Node.js 24 执行以下命令。

```sh
node build.mjs
node --check dist/server/index.js
```

如有监控台导出的备份，可在本机执行 `node check.mjs /path/to/backup.json`。测试使用内存数据库验证管理员登录、历史恢复和主要查询。请将真实备份留在仓库之外。

省略备份路径时，`node check.mjs` 使用测试商品验证闲鱼任务的认证、立即采样、整点去重和读数回传。

## 部署

在 Sites 中注册或选择站点，将站点 ID 写入 `.openai/hosting.json` 的 `project_id`，然后重新构建并通过 Sites 发布。仓库里提供可复用的配置，部署时由 Sites 应用 `drizzle/` 中的 D1 迁移。

`LINKWATCH_OWNER_EMAIL` 用于识别站点所有者。`LINKWATCH_MANAGED_ADMIN` 是可选的托管管理员凭据配置，使用时应通过 Sites 的运行时机密设置。

监控站的定时任务关联到 Sites 发布的 MCP 服务，由 `sample_xhs_batch` 分批处理小红书目标。GitHub 上的源代码更新和 Sites 发布是独立操作。

## 闲鱼本机采集器

此功能需要本机专用浏览器保持登录并运行。Sites 的运行时机密 `LINKWATCH_XIANYU_COLLECTOR_TOKEN` 和本机同名环境变量使用同一个随机的 64 位十六进制令牌。这是采集器与站点之间的专用令牌。私有站点另外使用 Sites 提供的服务访问令牌，本机变量名为 `LINKWATCH_SITE_SERVICE_TOKEN`。

本机完成 `python -m monitor.xianyu_pool --login <闲鱼商品链接>` 和普通采样验证后，可配置 `LINKWATCH_SITE_URL` 为该站点的 HTTPS 根地址，再运行 `python -m monitor.xianyu_sites`。本机进程主动领取立即采样请求，每个北京时间整点后领取一次该时段的启用商品任务，并回传商品想要数或失败状态。闲鱼登录态保存在本机专用浏览器。

采集进程执行任务时每 20 秒尝试续租。采样结果先保存在本机 SQLite，重启时优先回传，站点按实际采样时间记录。若任务已经被其他进程重新领取，旧读数仍保存在本机，等待核对。按闲鱼现行访问规则，真实账号的自动化访问须先获得平台书面许可。
