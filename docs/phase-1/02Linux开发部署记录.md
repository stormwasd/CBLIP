# Linux开发验证部署记录

日期：2026年12月4日。最新状态：Linux内网开发环境及独立EG+K8s运行验证环境已部署；远程执行、固定项目文件/网络隔离、检查点与计划重启恢复通过，正式身份授权/撤权、跨节点存储及HA继续待验。页面原型延后。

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
| 实际Jupyter远程运行验证 | http://192.168.0.24:18766/runtime/lab | 与原实验室使用相同开发密码；专用EG、远程Kernel和共享项目目录，关闭RTC |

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

后续追加的真实EG验证见下文；真实业务授权、跨节点存储、多节点HA、GPU、真实业务接口和容量指标继续按分阶段计划推进。

## 后台运行平台追加验证

新增独立Compose项目 `cblip-runtime`，没有重建原网页或实验室。K3s与kubelet工作目录、项目数据在 `/data/cubelet/cblip-runtime`，避免原系统盘96%使用率触发DiskPressure；没有降低驱逐阈值、清理其他项目或修改Docker daemon。最终节点Ready、DiskPressure=False、PVC Bound，探针Kernel全部退出，网关/存储服务就绪，原网页与实验室保持healthy。

网关仅监听服务器回环 `127.0.0.1:18765`，不直接提供LAN业务入口。现有 http://192.168.0.24:18764/ 继续可访问；该页面不能提交正式任务。新运行链路由程序调用验证，符合先建设后台的范围。

| 真实检查 | 结果 | 证据 |
| --- | --- | --- |
| EG创建K8s Kernel、连续片段保留变量与函数 | 通过 | verification/phase1/evidence/linux-runtime-k8s.json |
| 固定A/B目录及独立Python状态、伪造项目环境不能改挂载 | 通过 | 同上 |
| 跨Kernel与到集群API的TCP访问被NetworkPolicy阻断 | 通过 | 同上 |
| 非root、无服务账号Token/网关凭据、网关无Secrets列举权限 | 通过 | 同上 |
| 独立服务Pod与Kernel双向读写同一PVC项目文件 | 通过，仅单节点hostPath | 同上 |
| 正常释放与丢Pod后显式恢复业务节点/函数/变量/文件 | 通过 | 同上 |
| 执行超时不重发、确认旧Pod退出后才恢复、损坏快照拒绝 | 通过 | 同上 |
| Kernel全部停止后替换网关及重启K3s容器，再显式恢复 | 2项通过 | verification/phase1/evidence/linux-runtime-restart.json |
| Postman已保存请求：认证发现、匿名拒绝、错误Token拒绝 | 3请求/4断言通过，退出码0 | verification/phase1/evidence/postman-runtime-cli.txt |
| 最终节点、Pod、镜像ID、端口和原服务健康状态 | 通过 | verification/phase1/evidence/linux-runtime-deployment.json |

完整运行探针13项通过，重启后再次执行仍通过；最后单次Kernel启动约2.64秒，新Kernel启动并恢复约3.40秒。这是小样例的单次测量，既不是恢复SLA，也不能推导并发容量。重启探针中的约4.4至4.6秒仅统计服务已就绪后的新Kernel创建/校验/关闭，不包含集群恢复时长。

实际修复包括：适配EG当前版本的kernelspec白名单，补齐非root系统用户，限制上游launcher向Kernel转发的环境，以及等待Pod消失而不只信任删除HTTP204。Kubernetes仍会提供默认API地址环境变量；验证检查真实网络不可达与无凭据，不将地址变量当作授权。

该网关仍是受信内部组件，固定项目A/B是验证夹具，不是用户授权服务。检查点仍为技术探针；正式实现需要数据库登记、原子提交、环境版本校验、租约/运行代次、外部连接与副作用核对。计划重启前已停止Kernel，不代表活动会话自动接管。hostPath PVC不提供NFS/RWX或多节点HA。G07因此保持部分通过，阶段1整体仍为进行中。

复现及运维见verification/phase1/runtime/README.md。下一步按阶段2实现正式任务服务：持久化任务与执行记录、唯一执行编号去重、排队配额、并发租约、状态/结果接口及服务重启核对，并补齐业务授权测试；真实SSO等外部对接仍单独保留待验项。

## 实际Jupyter闭环追加结果

后续按客户方案复核补齐了实际Jupyter连接远程Kernel和共享文件的闭环，详见[运行闭环验收指南](04运行闭环验收指南.md)。新Compose项目cblip-runtime-bridge、容器cblip-runtime-bridge-lab、专用gateway-bridge与原18764实验室及原A/B网关独立。Jupyter与project_a Kernel均挂载数据盘的data/projects/a到/workspace。

后台9项、浏览器5项和Postman的8项断言通过。浏览器新输入double(a)返回84，并确认WebSocket连接恢复后的同一Kernel；CSV查看器实际显示126。测试在容器运行时终止本次Kernel后确认进程已死，再重建Jupyter会话恢复；最后只保留一个明确记录的恢复会话供人工验收，其他本轮测试会话已关闭。

新入口不是正式业务前端，也未实现普通Restart Kernel后的自动恢复。Notebook仍由显式调用程序写入与恢复，未实现正式任务数据库、分布式执行互斥、真实业务授权或NFS/RWX。原18764实验室及其用户Notebook未重建、未迁移；恢复前后状态和固定样例访问说明见新验收指南。
