# 阶段2任务服务部署

阶段5后台回收已接入同一部署，增加0003业务上下文、规则和记录表，沿用runtime-stage3-v2，不更新Kernel环境。扫描器在Worker内生成持久化RELEASE意图，实际保存和退出确认仍由持有任务锁的Worker完成。项目规则默认关闭，业务默认ACTIVE保护；使用见`docs/phase-5/02后台管理与回收使用指南.md`。`.deploy/compute/overrides.json`支持`recycling`扫描参数。当前测试环境将`policy.max_tasks_per_project`从8调至32以容纳反复故障验收留下的待核对历史；`max_active_kernels`仍为4，增加准入配额不代表测出了32任务的容量。正式业务接入和跨节点HA仍待后续验收。

开发继续使用Windows dev；Linux只检出已提交源码。此部署独立于18764标准实验室和18766阶段1验证入口，使用cblip-tasks命名空间、独立MySQL及data/managed存储。不要停止或清理其他项目。

2026年12月7日已接入阶段3节点检查点。阶段2证据保留，最新使用步骤和边界见docs/phase-3/02检查点使用与支持范围.md，验收见03实现与验收记录.md。部署途中网络中断时，先核对服务器实际进程、Pod、Job和日志，不能因为SSH断开就推断远程命令没有继续运行。

## 组成

- MySQL：独立Compose项目cblip-tasks-data，容器cblip-tasks-mysql，数据盘managed/mysql；不发布主机3306端口。
- API：FastAPI，接受任务和执行请求，MySQL事务提交后返回；不在API请求里运行Python。入口18767。
- Worker：数据库持久化队列、每任务MySQL GET_LOCK、带代次和期限的租约。发送代码前记录DISPATCHING及message_id，失联后UNKNOWN，不重放。
- 阶段3：成功节点自动保存、显式checkpoint/release/restart/recover。Worker挂项目数据和专用私有checkpoints子目录；签名密钥只给Worker。自动恢复只针对明确暂停任务的后续新提交；未知结果仍需业务核对。
- gateway-a/b、jupyter-a/b：独立项目固定环境/Token/挂载；Jupyter后端无对外端口，只允许Worker访问。
- viewer-a：原生Jupyter只读入口18768/tasks/lab。使用原开发实验室密码，但不允许运行、Kernel连接、文件写入或删除。只能查看测试项目A；不是生产用户授权页面。
- 查看器的Contents和原始下载逐级使用目录描述符与O_NOFOLLOW，拒绝符号链接及特殊文件；Notebook上限32MiB，其他文件4MiB，目录2000项，超限413。禁用动态导出；首次选择“No Kernel”查看结果，原生菜单仍可见，写入和执行由服务器拒绝。
- Worker仅有Pod get/list和单个测试节点get权限，没有Pod创建/删除/exec或Secret列表权限。网关按需创建Kernel，NetworkPolicy隔离项目间及到其他组件的访问。

## 首次部署与更新

前置：阶段1runtime与bridge已部署；原实验室密码哈希已存在；受信CoreDNS镜像已导入或保存在.deploy/coredns-image.tar。

```bash
cd /home/lhj/Work/LLM/CBLIP
bash deploy/compute/bootstrap.sh > .deploy/compute/evidence/bootstrap.log 2>&1
```

首次新增18767/18768主机端口会重建本项目K3s容器，脚本拒绝存在Kernel Pod时执行该动作。先通过既有会话明确关闭本项目验收Kernel，Notebook文件保留。18764实验室不依赖此集群。后续更新应先暂停新提交并核对在途执行，不能将滚动替换当作无损接管。

prepare.py只在忽略目录生成Token、数据库密码、检查点签名密钥及带哈希授权配置。持久化secret目录不删除、不重新随机生成既有密码；Token不放入URL或Git。0002仅新增检查点/策略/操作/核对表，保留0001；API/Worker启动与readyz检查schema及已登记环境。发布使用明确--upgrade-environment，要求新环境ID且无活动绑定/执行；旧任务不改环境，历史Notebook仍可读。

当前环境runtime-stage8-v1、Kernel镜像cblip-tasks-runtime:stage8-v1；新Kernel代码需新环境ID/镜像标签。不要修改已登记标签指向不同内容，也不要删除签名密钥，否则旧备份无法验证。私有备份与数据库应一致备份；目前没有主备或跨节点存储切换。

运维限额可在.deploy/compute/overrides.json中配置policy/checkpoint_limits；只接受整数及已知范围，不能借配置修改项目归属、路径或镜像。默认32MiB/检查点、8MiB/指定文件、128检查点/任务、256控制操作/任务、控制操作45秒、最低空闲256MiB。上限可配置不表示已达到该容量。达到留存上限会阻塞并报错，不自动删历史。

当前MySQL使用服务器已有mysql:8.4的实际不可变镜像ID；测试集群使用固定K3s版本。API和Jupyter镜像按Git提交标记，runtime记录实际镜像ID。下游完整依赖锁在实际构建后记录，配置阈值不代表实测容量。

MySQL位于本项目Docker网络，配置中保存经检查的私网IP；若手工重建数据库容器导致IP变化，需重新prepare并发布config，而不是继续运行旧连接配置。本阶段是单服务器验证部署，不具备数据库故障自动切换能力。

## 使用

浏览器批量上传入口为`http://192.168.0.24:18767/tasks/submit`。使用科研用户名和密码登录，research-a映射项目A，research-b映射项目B。批次页面允许上传多个`.py`文件、设置单脚本时限并查看每个脚本的输出；当前工程Kernel使用项目部署中的CPU资源规格。开发入口为HTTP，公网或不受信任网络使用前必须配置HTTPS。

```bash
# 在服务器使用私有Token文件，密码无需复制到命令行。
python3 services/compute/client.py demo
python3 services/compute/client.py checkpoint-demo

python3 services/compute/client.py status task_xxx
python3 services/compute/client.py result exec_xxx

# 继续提交需要使用最新notebook_revision；网络重试必须沿用同key及原请求内容。
python3 services/compute/client.py submit task_xxx \
  --execution-key node-c-001 --node C --revision rev-2 --file /path/to/code.py

python3 services/compute/client.py cancel task_xxx --key cancel-001
```

demo会保留任务与Kernel以便后续片段调用；用完明确cancel。普通查看页面不会连接或重建任务Kernel。程序断开后再次调用相同task_id才是继续同一上下文；新建任务不会自动拥有旧变量。

完整请求形状见postman/specs/compute.openapi.json、docs/phase-2/01接口与执行语义.md和docs/phase-3/01需求对应与恢复合同.md。checkpoint-demo包含保存、释放、新Kernel恢复继续；其他CLI动作见阶段3指南。Kernel意外丢失后仍先NEEDS_REVIEW，显式恢复或核对未知副作用后继续，不盲目重放。

## 检查

```bash
docker exec cblip-runtime-k3s kubectl -n cblip-tasks get pods,jobs,pvc
docker exec cblip-runtime-k3s kubectl -n cblip-tasks logs deployment/worker --tail=50
docker exec cblip-runtime-k3s kubectl -n cblip-tasks logs deployment/api --tail=50
docker logs cblip-tasks-mysql --tail=30
curl http://192.168.0.24:18767/healthz
```

healthz仅进程活性；readyz检查数据库迁移版本。运行验收脚本前确保没有人在使用该阶段2验证服务：脚本会替换API/Worker，并终止其自己提交的任务Kernel及Worker进程。

```bash
.deploy/runtime-client/bin/python services/compute/tests/verify_live.py
.deploy/runtime-client/bin/python services/compute/tests/verify_checkpoints_live.py
.deploy/runtime-client/bin/python services/compute/tests/verify_reconciliation_live.py
.deploy/runtime-client/bin/python services/compute/tests/verify_file_rewind_live.py
.deploy/runtime-client/bin/python services/compute/tests/verify_replicas_live.py
```

真实服务验收、Postman请求断言、只读页面验证及自建依赖模拟分别保存证据。模拟失败响应检查不能替代真实MySQL/Jupyter/EG/K8s执行验证。发布时记录源码提交、镜像ID、迁移版本、原服务健康与所有未验事项。
