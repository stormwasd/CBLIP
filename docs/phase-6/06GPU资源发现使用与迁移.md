# GPU资源自动发现、查询与迁移

本功能读取Kubernetes登记的设备资源，不依赖当前服务器的型号、节点名称或固定GPU数量。GPU驱动及device-plugin/GPU Operator必须先让节点登记资源；平台不会扫描远端宿主PCI设备或自动替其他项目安装驱动。当前科研镜像支持NVIDIA CUDA及对应MIG资源；AMD/Intel常见资源可以发现，但会标记运行镜像尚不支持，不生成可运行的CUDA规格。

## 使用

科研入口仍为http://192.168.0.24:18769。登录并打开或刷新启动页，会按当时的集群和本人权限生成CPU/GPU规格，展示GPU型号和当前可申请名额。没有登记GPU时仅提供CPU；型号标签缺失会显示unlabelled，不猜测型号。已有个人服务器需先保存、停止后才可重新选规格。

GPU调度名额可能代表整卡、MIG或集群共享副本。当前可申请数会扣除所有命名空间的未结束Pod请求，考虑节点健康、cordon、taint/toleration、个人存储节点约束和科研命名空间配额。查询是快照，不能作为资源预留，也不能代表显存空闲量或GPU利用率。客户端提交后再次实时检测，Kubernetes负责最终分配；GPU名额不会静默改用CPU。

查询接口：`GET /hub/api/resources/gpus`，使用当前启用账号的Hub身份，Cookie方式遵守Hub的XSRF要求。返回observed_at、cache_age_seconds、节点/型号/调度资源、集群总数/请求数/剩余数、配额及本人allocation。普通用户不能查询其他身份视图。服务research-operator可用既有私有Token带`?user=research-a`查看对应已启用账号；账号、Token、Cookie均不写入公共命令或Git。

成功但零GPU返回200和零数量；采集故障返回503，不能把未知当作零。匿名、停用或无权限身份返回403。完整合同见05GPU自动发现与分配合同.md及postman/specs/research-gpu.openapi.json。Postman保存请求在collections/gpu-discovery，使用已有私有research.environment.json运行，不上传云报告。

## 部署策略

`.deploy/research/overrides.json`是私有运行配置。保留现有字段后按需要调整：

| 字段 | 含义 |
| --- | --- |
| gpu_mode | auto（默认）、enabled、disabled；disabled强制不提供GPU申请，其他模式按真实登记资源提供，不虚构设备 |
| gpu_local_setup | 是否运行本项目Docker K3s的本机CDI适配器；现有gpu_enabled布尔值兼容映射，true映射auto |
| gpu_quota_limit | 本命名空间标准nvidia.com/gpu的策略上限；默认2147483647表示不额外限制物理集群容量，实际分配始终受节点资源与其他配额约束 |
| home_node_selector | 个人存储必须运行的节点标签；本机目录/容量卷必须固定，单节点部署从真实hostname标签推导 |
| gpu_tolerations | GPU规格允许的Kubernetes taint tolerations；默认仅容忍nvidia.com/gpu的NoSchedule污点 |
| image_pull_policy | 本地开发Never；多节点使用已分发的镜像或镜像仓库，并按需配置IfNotPresent |
| runtime_node_selector | 固定镜像兼容的节点系统/架构，当前默认Linux/amd64；其他系统或架构的GPU会被排除，换架构须先构建并验证对应镜像 |

本机CDI适配器只处理本项目单节点Docker K3s，按UUID生成所有本机NVIDIA设备的规格并记录真实型号，不再要求恰好一张卡。没有nvidia-smi或检测无设备时跳过，CPU部署继续；工具/驱动错误明确报错。现有托管集群应设置gpu_local_setup=false，复用其GPU Operator或设备插件，不能把本机驱动目录复制到其他节点。

GPU型号优先读取nvidia.com/gpu.product，适用于已有GPU Feature Discovery的集群；本机适配器维护项目自己的cblip.io/gpu-model标签。GPU资源新增、占用、释放、节点健康和配额变化由采集器读取，开关及存储/镜像等部署策略变更需在保存并停止个人服务器后重新部署。

## 已有集群的接入条件

资源发现服务本身在任意标准Kubernetes运行，不使用Docker socket或固定IP；使用Pod内ServiceAccount、TLS和只读API。部署生成器支持环境变量`CBLIP_KUBECTL_COMMAND`传JSON argv，例如`["kubectl","--context","目标上下文"]`，从目标集群生成API网络白名单，不经过shell拼接。

已有集群可配置storage_mode=existing-pvc、home_claims（每个注册账号对应独立PVC）、hub_claim（独立Hub状态PVC）、home_node_selector={}，从而复用已准备且Bound的卷；本机模式仍为local。生成器拒绝Hub/用户共用同一个PVC，以及无节点约束的本地PV。GPU选择还会检查实际PV的nodeAffinity，不能因另一节点GPU空闲就绕过存储限制。

跨节点个人卷需要实际支持该部署拓扑的CSI/共享存储，Hub当前仍是单实例单写状态。镜像需在可能调度到的节点可用，API网络策略需与目标集群CNI匹配，已有卷权限需允许科研UID1000读写；外部CSI容量由存储端保障并独立验证，不套用本机ext4守卫。这里提供资源发现和配置接入能力，不表示已经在客户多节点硬件上完成整个平台安装、数据库HA或共享存储验收。

## 可靠性与运维

GPU采集器为两个无状态副本，优先跨节点分布并配置PDB。每个副本把并发刷新合并为一次读取，展示查询使用3秒缓存；GPU申请强制刷新。API读取有连接/总时限、分页和安全上限，不返回不完整统计，不在失败后继续把旧空闲数当作当前值。只读查询可短暂重试，Pod创建不会因查询重试而重复提交。

采集器故障时，CPU规格保留且CPU申请不依赖GPU预检查；若Kubernetes本身不可用，新CPU Pod同样无法创建。节点调度和配额竞争由Kubernetes最终裁决，配额拒绝转换为明确409，而非普通500。创建异常日志只记录Pod名和状态码，不打印含个人Hub Token的整个Pod。

```bash
docker exec cblip-runtime-k3s kubectl -n cblip-research get deployment,pods,pdb -l component=gpu-inventory
docker exec cblip-runtime-k3s kubectl -n cblip-research logs deployment/gpu-inventory --tail=30
docker exec cblip-runtime-k3s kubectl get nodes -o custom-columns=NAME:.metadata.name,GPU:.status.allocatable.nvidia\\.com/gpu
```

两副本采集器不是整个科研平台的生产HA证明。当前Hub、数据库、本地个人卷和物理GPU仍有各自单点；多节点GPU硬件、完整HA、容量和长期稳定性继续按阶段7验收。
