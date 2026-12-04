# Linux开发验证部署记录

日期：2026年12月4日。状态：Linux内网开发验证环境已部署；阶段1的EG+K8s、真实身份与隔离等门槛继续待验。页面原型仍未确认。

## Git与开发方式

- 仓库：https://github.com/stormwasd/CBLIP 。main已推送初始需求与验证基线；dev承载后续开发和部署配置。
- Windows开发目录：D:/Work/Normal/CBLIP，当前分支dev。
- Linux部署目录：/home/lhj/Work/LLM/CBLIP，跟踪origin/dev。
- 初次服务器通过GitHub克隆；后续因服务器直连GitHub超时，使用本机已push的dev生成Git bundle，传输后核对完整提交并快进。origin仍为GitHub，没有在服务器上直接修改跟踪源码。
- AGENTS.md记录dev开发和服务器仅部署的工作约定。未把SSH密码、实验室凭据、运行目录、会话数据库或虚拟环境提交到Git。

## 访问入口

| 用途 | 地址 | 身份与边界 |
| --- | --- | --- |
| 部署入口 | http://192.168.0.24:18764/ | 内网主页 |
| 原型讨论稿 | http://192.168.0.24:18764/prototype/ | 未确认、模拟操作 |
| 真实协作实验室 | http://192.168.0.24:18764/jupyter/lab/tree/collaboration.ipynb | 独立实验室密码，不是SSH密码 |

密码由服务器首次部署随机生成，Jupyter使用Argon2哈希。明文仅在服务器.deploy/access.json及本机被忽略的验证凭据副本中；本文不包含密码。用户可从入口点击进入相应页面。地址只能从能访问192.168.0.24的内网/VPN使用，尚未提供公网域名或TLS。

## 部署内容

- 独立Docker Compose项目cblip：Nginx入口与非root JupyterLab实验室。
- Notebook、协作数据库和会话状态保存在.deploy/workspace与.deploy/state，Git更新不清空数据。
- 固定Python基镜像digest、完整Linux依赖锁、Nginx官方镜像源digest；镜像按Git提交打标签。
- 配置健康检查、unless-stopped重启、日志滚动、CPU/内存/PID限额，清空Docker注入的继承代理。
- 服务器Docker服务已检查为开机启用；没有修改其他项目容器、daemon设置或系统防火墙。
- 构建期间Docker Hub不可达，Web镜像使用public.ecr.aws/docker/library/nginx官方镜像源。

这是一台服务器上的单实例验证部署，不是跨节点高可用，也不是完整业务系统。

## 实际验证证据

| 验证 | 结果 | 证据 |
| --- | --- | --- |
| 从开发电脑访问主页、原型、健康检查与登录页 | 通过 | verification/phase1/evidence/linux-deployment.json |
| 匿名Notebook数据拒绝、错误密码拒绝、有效密码登录 | 通过 | 同上 |
| 两独立浏览器会话共同编辑，WebSocket经Nginx代理 | 通过 | 同上；linux-jupyter.png |
| Linux真实Python执行返回84，修改及输出保存 | 通过 | 同上 |
| 重建实验室容器后Notebook、协作修改与输出仍保留 | 通过 | verification/phase1/evidence/linux-persistence.json |
| 重建后再次建立WebSocket并继续共同编辑 | 通过 | 同上 |
| 内核与检查点7项故障测试在Linux容器执行 | 7通过，约14.64秒 | verification/phase1/evidence/linux-kernel-tests.xml |
| Web与实验室容器健康检查 | 均healthy | 部署命令及最终状态核对 |

两会话使用共享开发实验室密码，不代表不同业务用户SSO、权限收回或多租户隔离已通过。容器重建后内存变量不自动恢复；本轮持久化验证针对文件和输出，Kernel状态恢复由专门的7项探针验证。两类证据分别记录。

## 继续推进与运维

部署说明、Git bundle应急同步、查看密码及更新命令见deploy/README.md。后续仍在本机dev开发并提交，服务器拉取已提交版本后发布。当前不是每次push自动部署；每次发布需要执行更新并通过检查。

剩余必需技术验证：EG远程Kernel完整链路、Notebook服务与远程Kernel共享存储、真实授权及直接代码隔离；多节点HA、GPU、真实业务接口和容量指标继续按分阶段计划推进。本次可访问环境不关闭这些门槛。
