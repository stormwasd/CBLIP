# 阶段1：Jupyter与远程运行闭环

目标对应客户方案第10至13页：程序通过Jupyter接口创建Notebook和会话，代码通过Jupyter WebSocket、EG在Kubernetes运行，实际Jupyter与Kernel访问同一项目文件，调用程序显式恢复后继续下一段。

## 接口与范围约定

本阶段复用Jupyter Server 2的原生API，没有新增正式业务任务API。验证身份是共享实验室身份，固定项目A；真实项目授权、MySQL任务登记、执行租约和自动恢复仍在后续阶段。

| 调用 | 用途与预期 |
| --- | --- |
| GET /runtime/api/kernelspecs | 已认证返回200，仅project_a；本地python3和project_b不可用 |
| PUT /runtime/api/contents/{path} | 创建目录/Notebook/文本，Notebook保存代码、真实输出、异常和样例任务标记 |
| POST /runtime/api/sessions | 传path、type=notebook、kernel.name=project_a，返回201及session/kernel ID；EG创建真实Pod |
| GET /runtime/api/sessions/{id} | 返回当前Notebook路径与Kernel绑定 |
| WebSocket /runtime/api/kernels/{id}/channels | Jupyter消息协议5.3；按msg_id关联输出、execute_reply和idle后才确认完成 |
| DELETE /runtime/api/sessions/{id} | 正常204；调用程序继续确认旧Pod已消失，再允许创建替代会话 |

程序使用独立Token请求；浏览器使用与原实验室相同的开发密码。两个Token只挂载到Jupyter服务端，远程Kernel不挂载。匿名Notebook请求必须被拒绝。该环境不提供正式用户SSO或项目授权。

Notebook只由验证调用程序串行写入，测试期间不要在浏览器编辑同一个样例。此入口关闭RTC，避免整文档REST写入与共享文档状态冲突；原实验室不受影响。执行结果未知时不能自动重发，本阶段没有生产级分布式并发控制。

专用镜像同时关闭RTC前后端并恢复原生Notebook执行插件；网关只在认证后允许列举Kernel，供Jupyter前端关联会话。不能只停用RTC服务端而保留其前端文档提供器，否则Notebook会一直等待协作接口。

## 部署

保留原18764实验室及数据。新入口为 `http://192.168.0.24:18766/runtime/lab`；专用网关gateway-bridge仅提供project_a，原A/B网关保持独立。

前置：runtime/bootstrap.sh已部署；.deploy/runtime-k8s/cluster.env指向独立数据盘；原实验室密码哈希已存在。

```bash
cd /home/lhj/Work/LLM/CBLIP
bash verification/phase1/bridge/bootstrap.sh

CBLIP_BRIDGE_TOKEN_FILE="$PWD/.deploy/runtime-bridge/secrets/token" \
CBLIP_BRIDGE_REPORT="$PWD/.deploy/runtime-bridge/evidence/linux-runtime-bridge.json" \
  .deploy/runtime-client/bin/python verification/phase1/bridge/verify_bridge.py --keep-kernel
```

默认运行结束关闭测试会话。`--keep-kernel`仅保留最后一个恢复后的会话供人工查看，报告给出明确的Notebook地址和Kernel ID。普通Kernel重启尚不触发自动恢复；保留会话关闭后需要调用程序显式恢复，不能靠页面显示的历史输出判断内存仍在。

Jupyter挂载 `/data/cubelet/cblip-runtime/data/projects/a` 到 `/workspace`，与远程project_a Kernel挂载同一个目录。当前仍是单服务器hostPath，不等同于NFS/RWX或跨节点共享存储。样例按独立任务子目录创建文件，不覆盖原实验室文件。

## 验收流程

1. 调用程序创建独立bridge-demo目录及Notebook，通过Jupyter会话启动远程Kernel，核对真实Pod和执行返回的hostname。
2. A片段建立a=42和double函数，生成result.csv；调用程序通过Jupyter Contents读取文件，再写文件供远程Kernel读取。
3. 故意执行除零，确认Notebook保存真实错误与输出。
4. 保存选定变量/函数及A完成/B待执行的manifest，正常关闭并确认旧Pod退出，再通过新的Jupyter会话恢复。
5. 将a修改为999但不备份，从容器运行时向本次Kernel容器进程发送SIGKILL；确认容器进程终止，清理旧会话，再新建会话恢复a=42。
6. 调用程序执行B得到126，确认未重跑A，final.csv与Notebook输出一致；损坏快照拒绝加载。
7. 在浏览器打开报告中的同一个Notebook，查看输出、CSV、当前远程Kernel，并执行新单元格验证恢复状态。

检查点是明确选定对象的机制样例，manifest节点记录不是工艺编排引擎；工艺流程仍由业务控制程序驱动。校验和仅检测意外损坏。文件没有版本回滚、外部连接没有自动重建，业务副作用没有恰好一次保证。真实任务服务需补齐数据库登记、原子发布、文件版本、环境校验、租约及权限。
