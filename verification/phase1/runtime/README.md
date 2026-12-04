# Linux后台运行链路验证

独立Compose项目 `cblip-runtime`，只管理容器 `cblip-runtime-k3s`、节点 `cblip-runtime-node` 和命名空间 `cblip-runtime`。现有 `cblip` 网页与JupyterLab不依赖此集群。这里是单节点可复现验证环境，正式任务服务按后续阶段建设。

## 当前配置

- K3s v1.34.2-k3s1，原生NetworkPolicy保持启用；3 CPU/4GiB容器限制。
- EG 3.5与Python launcher使用独立镜像及依赖，避免和JupyterLab依赖冲突；上游launcher由 `../upstream-launchers.json` 校验。
- 项目A/B由受信kernelspec固定，非root Kernel仅挂载本项目目录，不挂载服务账号Token。调用方不能通过KERNEL_PROJECT改变挂载。
- 网关的命名空间Role仅允许Pod操作；Kernel之间及到集群API的TCP流量由NetworkPolicy阻断。Kernel默认也不能访问外部数据库、互联网和DNS，真实外部连接需后续显式开放并验证。
- PV是单节点hostPath支持的Retain PVC；声明2GiB不是hostPath磁盘配额，不提供NFS/RWX、跨节点存储或HA。
- 网关只映射服务器 `127.0.0.1:18765`，使用独立随机Token。这是受信后台组件，尚无业务用户/项目授权服务，不应直接开放给最终用户。

## 部署与复现

仅在Linux服务器Git检出已提交dev后执行。脚本拒绝跟踪源码存在未提交修改；构建、导入镜像并按镜像ID更新Pod。

```bash
# 可选：在忽略目录配置本项目独立的数据盘目录，路径必须为绝对路径。
# 当前服务器已经配置 /data/cubelet/cblip-runtime；不要重复创建或改其他项目目录。
cat .deploy/runtime-k8s/cluster.env
python3 -m venv .deploy/runtime-client
.deploy/runtime-client/bin/python -m pip install -r verification/phase1/runtime/requirements-client.lock.txt
bash verification/phase1/runtime/bootstrap.sh

CBLIP_GATEWAY_TOKEN_FILE="$PWD/.deploy/runtime-k8s/secrets/token" \
CBLIP_RUNTIME_REPORT="$PWD/.deploy/runtime-k8s/evidence/linux-runtime-k8s.json" \
  .deploy/runtime-client/bin/python verification/phase1/runtime/verify_runtime.py

# 仅在无人使用本验证集群时运行；会替换网关并重启本项目K3s容器。
# 脚本确认没有Kernel Pod后才执行计划重启，不能与执行探针同时运行。
CBLIP_GATEWAY_TOKEN_FILE="$PWD/.deploy/runtime-k8s/secrets/token" \
CBLIP_RESTART_REPORT="$PWD/.deploy/runtime-k8s/evidence/linux-runtime-restart.json" \
  .deploy/runtime-client/bin/python verification/phase1/runtime/verify_restart.py
```

客户端虚拟环境使用Python3.12、httpx0.28.1、websocket-client1.9.2；容器内Python3.11与EG依赖见 `../requirements-gateway.txt`。凭据只保存在忽略目录，禁止提交。

服务器直接访问DockerHub不稳定时，先从受信来源获取K3s和sandbox镜像，经本机导出/SFTP传输。K3s镜像由Docker load导入；可选 `.deploy/pause-image.tar` 由bootstrap导入本项目containerd。当前sandbox来源 `rancher/mirrored-pause:3.6`，上游拉取digest为 `sha256:74c4244427b7312c5b901fe0f67cbc53683d06f4f24c6faee65d4182bf0fa893`。不要降低磁盘驱逐阈值或停用NetworkPolicy来绕过环境问题。

数据盘目录下分别保存 `k3s`、`kubelet`、`data/projects/a`、`data/projects/b`。移动K3s目录时也要移动kubelet工作目录，否则节点可能继续按系统盘空间触发DiskPressure。仅节点Ready且DiskPressure=False后继续。

## 检查范围与限制

`verify_runtime.py`验证认证发现、真实远程执行、连续片段Python状态、固定项目文件/状态与网络隔离、独立服务Pod共享文件、正常释放/强制丢Pod/执行超时后的显式恢复、损坏快照拒绝及RBAC限制。删除HTTP返回成功后继续等待旧Pod消失，未确认退出时阻止恢复。

`verify_restart.py`验证所有Kernel停止后，网关替换及K3s容器重启仍可读取检查点并启动新Kernel显式恢复。它不验证活动会话自动接管，也不模拟服务器磁盘或多节点故障。

本探针的dill快照与业务节点manifest仅证明机制。校验和检测意外损坏，不防止快照与manifest被同时恶意修改；正式实现还需可信检查点登记、原子提交、版本与环境校验、数据库租约/运行代次及外部副作用核对。未知执行不自动重发。

HTTP访问检查保存在 `postman/collections/runtime-gateway`，本机经SSH隧道指向真实服务器，使用忽略目录中的私有environment文件运行，禁止云端上传凭据。CLI无需登录可本地执行；当前版本的 `--output` 需要登录，因此保留脱敏终端结果而不宣称已上传Postman工作区。

```powershell
postman collection run postman/collections/runtime-gateway `
  -e verification/phase1/.runtime/linux.environment.yaml --no-report-events
```

## 查看状态

```bash
docker exec cblip-runtime-k3s kubectl -n cblip-runtime get pods,pvc
docker exec cblip-runtime-k3s kubectl get nodes
docker compose -f deploy/compose.yaml ps
```

不要执行全局prune、清理其他项目目录或修改服务器Docker daemon。更新前后保留对应Git提交、镜像ID、测试报告及未通过项。
