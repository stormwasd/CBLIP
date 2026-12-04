# 集群复现步骤与当前限制

以下为隔离测试环境的操作清单，不是已验证的一键生产部署。当前本机曾发生内存不足、cgroup错误和集群退出，完整链路未通过；应先准备稳定测试环境。不要将该环境用于业务实验。

## 前置检查

- 独立测试Linux或可用WSL、Docker、足够磁盘和内存；不得通过停止不属于本项目的容器腾资源。
- 固定K3s镜像版本与digest。当前验证版本v1.34.2-k3s1，拉取digest：sha256:331ec2db7e78a5ccc5da6a744003079045e0b0ecc35b7d1733b7185c5f48829e。
- namespace、容器、卷及网络使用cblip-phase1前缀和cblip.phase1标签，不能复用无关业务资源。
- 本地服务端口只映射127.0.0.1；不将测试EG和Kubernetes管理接口公开。
- 本地hostPath只用于单节点持久化机制验证，不是跨节点NFS/RWX，不能通过G06完整门槛。

## 构建并导入镜像

1. 在仓库根目录执行fetch_launchers.py，校验固定上游代码。不要直接下载并执行未固定的安装脚本。
2. 以verification/phase1为构建上下文：`docker build -f Dockerfile.gateway -t cblip-phase1-runtime:0.1 .`。
3. 记录镜像ID，使用`docker save`导出并导入所用测试集群的containerd；不能因为主机Docker里有镜像就认为K8s内可以使用。
4. 本次单节点容器导入方式为`docker save cblip-phase1-runtime:0.1 | docker exec -i <本项目测试容器> ctr images import -`。独立集群应采用受控镜像仓库与digest引用。

## 准备存储和授权

1. 测试节点创建/cblip-phase1/project-a，由uid/gid1000读写；创建未挂载的project-b/private.txt作为负例。不要挂载项目根目录或Docker socket到Kernel。
2. 按deployment.yaml创建namespace、ServiceAccount、Role、RoleBinding、Deployment和Service。
3. gateway-auth Secret包含随机token；使用文件输入创建，避免把真实Token写入日志或提交到仓库。开发文件放.runtime，验证后按需轮换或删除。
4. EG必须配置EG_NAMESPACE=cblip-phase1、EG_SHARED_NAMESPACE=True；初次误用EG_KERNEL_NAMESPACE导致default命名空间RBAC拒绝，已修正，但完整修正结果尚待验证。
5. Kernel默认挂载project-a且不挂载服务账号Token；Role不授予全局cluster-admin。容器创建成功不等于跨项目隔离已通过，需执行真实负例。

## 验证与收尾

1. 等待节点Ready及Gateway Deployment就绪。
2. 将本地18765映射到测试Service；verify_gateway.py默认使用该回环地址。
3. 执行verify_gateway.py，检查远程代码、状态共享、文件持久化、删除重建、突然丢Pod、损坏备份、匿名访问和权限负例。
4. 测试Pod清理后核对残留资源，保存报告。脚本清理错误必须处理，不得忽略孤儿Kernel。
5. 停止本项目测试服务，不使用docker system prune或删除其他项目资源。清理命名卷前确认无需要保留的检查点、集群诊断和源码。

完整门槛通过前，不运行阶段2业务队列和真实实验任务；不将本配置直接推广为多副本高可用方案。
