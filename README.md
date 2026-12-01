# 设备台账与企业微信维保助手

网页端管理设备集合、独立设备、附件、故障记录与保养计划。可选企业微信助手支持授权用户私聊查询、确认后变更计划和到期提醒。

网页端登录后可查看设备、附件和导出业务数据。健康检查可供容器在登录前使用。

## 在新电脑上运行

1. 安装 Docker，克隆仓库，在项目根目录复制 `.env.example` 为 `.env`，自行设置初始管理员强密码。
2. 执行 `docker compose up -d --build`，打开 http://localhost:18080 。默认仅本机访问，首次启动创建空业务表和初始管理员。请勿指向生产数据目录。
3. 使用 Docker 的 Linux 宿主机须确保容器用户对绑定的数据和上传目录有写权限。HTTPS 环境设 APP_COOKIE_SECURE=1。
4. 可选机器人：在本地配置 Bot ID、Secret、授权用户 ID 和网页入口。启用云端前确认公司允许相关聊天内容发送给模型服务商，填写 DEEPSEEK_API_KEY，运行：

```sh
docker compose -f docker-compose.yml -f compose.wecom-agent.yml -f compose.deepseek.yml up -d --build --no-deps registry-agent
```

网页和机器人共享本项目的 runtime/data，附件在 runtime/uploads。不提交数据库、真实配置、附件、日志、备份或生产 Git 历史。此仓库用于源码管理，不是生产备份。
