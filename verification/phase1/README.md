# 阶段1技术验证工程

当前范围调整：先验证后台运行平台，实时共同编辑和可视化原型延后，已有协作验证仅保留为历史证据。阶段1当前必需项聚焦EG+K8s、持久化、固定环境、内核恢复和运行隔离；下文协作验收不再作为当前门槛。详见docs/phase-1/03运行平台优先范围.md。

状态：进行中，不能作为阶段1全部通过或生产可交付的声明。页面原型仍未确认；本目录只验证技术机制，不实现正式前端或中台业务API。

2026年12月4日最新结果：实际Jupyter与远程Kernel闭环 `bridge/verify_bridge.py` 9项、`bridge/verify_browser.cjs` 5项及Postman的8项断言通过，复现见[bridge/README.md](bridge/README.md)。原 `runtime/verify_runtime.py` 13项、`runtime/verify_restart.py` 2项及网关4项断言保留为独立组件证据。正式业务授权/撤权及跨节点存储仍待验。下文WSL失败、协作要求及镜像信息属于历史实验记录，以当前范围和quality-gates.json为准。

## 已运行的验证

| 验证 | 结果 | 范围 |
| --- | --- | --- |
| test_kernel_probe.py | 7项通过 | 真实Windows ipykernel进程与Jupyter消息协议、状态文件和故障行为 |
| verify_collaboration.cjs | 6项通过 | 真实JupyterLab协作组件、两个独立浏览器上下文，共用本地开发Token |
| Dockerfile.gateway | 构建成功，pip check通过 | EG 3.5独立Linux依赖环境；不是完整远程执行通过 |
| benchmark_local.py | 已测量 | 单机顺序样例，不能换算为生产并发或SLA |
| verify_gateway.py | 未通过 | 集群不稳定，最后一次请求连接失败，完整EG+K8s链路待验证 |

真实命名用户SSO、权限收回、跨项目直接读写隔离、NFS/RWX共享存储、多节点HA、GPU和真实业务脚本尚未通过。受控调试、数据库幂等、租约及代次、任务服务重启核对仍按阶段2至5实现，不能把探针中的线程锁当作分布式可靠性。

## 依赖与可复现性

- 本次客户端使用Python 3.11.11；requirements-client.lock.txt记录本机实际依赖。它是Windows验证环境锁，不能直接作为Linux镜像锁。
- JupyterLab 4.6.6和协作组件5.0.4需要Server 2/Client 8；EG 3.5.0需要Server 1/Client 6/pyzmq低于25。必须独立环境。
- 本次EG镜像为cblip-phase1-runtime:0.1，镜像ID和基镜像digest在evidence/build-summary.json中。测试镜像暂时同时携带EG及Python launcher依赖；生产镜像仍需按职责拆分并固定依赖。
- 上游launcher固定v3.5.0并记录文件SHA256，运行fetch_launchers.py校验或下载。它们来自Jupyter Enterprise Gateway上游，遵循BSD-3-Clause。
- 全部Token和运行文件在被忽略的.runtime目录；不提交、不在报告中输出。测试服务只绑定回环地址。

## 复现本地内核与协作验证

1. 在项目内创建独立Python虚拟环境，安装requirements-client.txt及requirements-collaboration.txt；Windows可优先使用已记录的requirements-client.lock.txt。
2. 执行：`python -m pytest verification/phase1/test_kernel_probe.py -q --junitxml=verification/phase1/evidence/local-kernel-tests.xml`。
3. 执行：`python verification/phase1/benchmark_local.py`。
4. 另开受控终端执行start_collaboration.py；默认127.0.0.1:18767，随机开发Token保存于.runtime。
5. 使用包含Playwright的Node环境运行verify_collaboration.cjs；通过CBLIP_CHROME指定本机Chrome路径。
6. 完成后使用带开发Token的POST /api/shutdown停止本项目Jupyter服务；不要停止其他Jupyter或浏览器进程。

脚本仅为技术探针。LocalKernel超时后禁止后续执行；需要停止、核对并由更高层业务协议处理，不能自动重发。检查点校验仅接受受管理目录；哈希检测损坏，不提供抵抗同时篡改数据和manifest的安全保证。

## Kubernetes测试环境

本机WSL Docker已实际可用；曾建立Ready的K3s节点并使EG Deployment就绪，认证kernelspec查询返回200。最初EG创建Kernel因namespace配置错误受到RBAC拒绝，配置已改为EG_NAMESPACE，修正后的完整链路尚未验证。随后发生过测试集群退出、cgroup设备配置错误以及Windows内存不足，不能宣布环境可靠。

两个测试容器cblip-phase1-k3s和cblip-phase1-k3s-v3已经停止，保留测试镜像和独立命名卷供诊断。未修改其他项目容器，也没有执行全局prune、修改Docker daemon或WSL配置。系统盘剩余不足1GiB时不应继续堆叠整套环境；应先恢复可用资源或换独立Linux测试环境。

deployment.yaml是单节点实验配置，hostPath不是跨节点共享存储或HA方案；测试关闭network-policy控制器，不能据此通过网络隔离验收。Gateway的Role仅限本namespace的Pod操作，Kernel不挂载Kubernetes服务账号Token。生产策略和直接代码越权仍必须实测。

准备环境后：校验launcher → 构建镜像 → 导入目标测试集群 → 创建独立namespace和随机gateway-auth Secret → 应用deployment.yaml → 运行verify_gateway.py。CBLIP_CLUSTER_CONTAINER可指定WSL中的测试容器名；独立远程集群需更换kubectl执行适配，不能直接照抄本机路径。启动和导入操作清单见cluster-steps.md。

## 质量门槛

quality-gates.json记录每项证据及尚未通过的能力。当前G05远程执行、G06单节点服务共享文件通过，G07仅固定项目隔离部分通过；正式身份撤权、跨节点共享存储保持待验。协作已按最新范围延后。后续依赖未验能力的上线验收不能提前关闭；高可用和性能采用故障注入、端到端正确性、p50/p95及资源曲线验证，单实例成功、增加副本或把超时调大均不等同于达标。
