# GPU自动发现与分配合同

本轮按用户要求扩展已有科研运行平台，不新增自定义管理页面。实现通用Kubernetes资源发现，不把本机型号、节点名或GPU数写死。资源发现与多节点存储/整个Hub的生产HA分别验收。

## 资源查询

新增GET /hub/api/resources/gpus，沿用Hub身份与CSRF规则，仅已启用科研账号和既有research-operator服务可查询。匿名403，停用/未授权身份403。200表示一次成功的Kubernetes资源快照，真实无GPU返回200及零数量；采集超时、RBAC不足或返回不完整为503，不把未知伪装为零。响应Cache-Control: no-store。响应不含其他命名空间、Pod、用户、环境变量或Secret。

返回observed_at、cache_age_seconds、resources、nodes、namespace_quota及当前用户的allocation。capacity为节点登记总名额，allocatable为设备插件报告的可分配名额，requested为所有命名空间未终止、已绑定Pod的有效GPU请求；free=max(allocatable-requested,0)。未绑定Pod的申请单列pending_requested，不捏造其所在节点。GPU/MIG/共享副本均为调度名额，不能混称物理显卡。显存占用/利用率不由该API推断。

allocation进一步考虑Ready、cordon、taint/toleration、节点选择条件、该用户已绑定个人PVC的PV节点约束及命名空间GPU配额。集群有GPU但本用户存储只能在CPU节点使用时，明确报告约束，不能把集群总数当作用户可申请数。最终Pod绑定和资源分配由Kubernetes确认，查询不构成预留或完整调度模拟。

## 申请

原生Hub动态生成CPU/GPU规格。无已登记GPU时CPU可正常启动；GPU忙时显示情况且申请明确409；发现失败时CPU表单可用，GPU申请503。GPU申请强制刷新，不使用展示缓存作准入保证；配额拒绝和调度器确认的GPU不足转换为明确冲突并清理未启动Pod。异步请求已接收时由启动进度报告最终结果，不保证竞争发生前客户端能得到同步结果。GPU总开关支持auto/enabled/disabled，默认auto；enabled在无资源时不能伪造设备。保留profile=cpu/gpu调用方式；新增按资源和型号生成的受控规格，禁止自定义镜像、节点或GPU数量。

GPU授权每次启动重新检查。普通科研Pod与Hub不获得跨命名空间管理权限。独立双副本只读采集服务使用nodes/pods只读及本命名空间配额/PVC读取和PV get权限；只返回聚合和调度约束。异步、有界超时、分页、单次在途刷新合并与短TTL缓存，采集故障不阻塞Hub主事件循环。服务Ready后才能接收查询；不保留过期成功结果作为当前可用数。

集群模式复用已安装的设备插件/GPU Operator，不在其他节点修改驱动。项目本机CDI适配器单独受控部署，支持本机多块NVIDIA设备并自动读取型号；无nvidia-smi/无设备时跳过，探测出错要明确报错。GPU配额改为可配置上限，不再固定1。新增节点后无需改Hub源码，使用统一的GPU资源名、型号标签和已适配的运行镜像。

## 验收边界

真实本机：资源发现、GPU Notebook计算、跨命名空间占用、并发争用/释放、配额、GPU授权、CPU运行、采集服务副本替换和故障恢复。零GPU用独立真实Kubernetes控制面和实际只读采集器验证成功返回零；宿主root inotify额度阻止额外kubelet，测试控制面明确无worker，不冒充另一台无GPU物理机器。CPU Pod在主集群实测。多节点混合/不可调度/绑定存储等用明确标注的单元测试验证。单节点GPU通过不宣称物理多GPU/多节点GPU调度生产验收。客户科学计算镜像、共享存储、完整HA仍有独立部署条件。
