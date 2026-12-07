# 云端实验室算力中心

2026年12月7日阶段5：后台Kernel管理、业务保护、配置化自动回收及记录已接入真实单节点运行链路。规则关闭和ACTIVE业务保护为默认，允许回收的任务先保存检查点，再确认旧Pod退出；后续新片段在新Kernel恢复继续。服务器可运行`python3 services/compute/client.py kernels`查看归属，或`python3 services/compute/client.py recycle-demo`验证自动回收续接。见[阶段5操作指南](docs/phase-5/02后台管理与回收使用指南.md)及[实现与验收](docs/phase-5/03实现与验收记录.md)。阶段4缺少客户接口暂缓，UI继续延后；多节点HA与生产容量仍待后续验收。

当前优先级已调整为先建设后台运行平台：脚本提交、任务执行、状态与结果查询、持久化、检查点恢复、资源管理与运行保障。可视化编写代码、嵌入编辑、原型和实时同编延后，不作为本轮前置验收条件；详细范围见[运行平台优先范围](docs/phase-1/03运行平台优先范围.md)。下文原型与协作条目保留为历史成果及后续接入参考。

2026年12月4日：Linux上已补齐实际Jupyter会话与页面、EG+Kubernetes远程Kernel、Notebook代码/输出/异常、共享文件和显式恢复继续的单节点闭环。9项后台、5项浏览器检查及8项Postman断言通过。新验证入口为 http://192.168.0.24:18766/runtime/lab ，原18764实验室保持独立。阶段1仍有正式授权与跨节点存储待验；尚未实现正式中台任务API或真实业务接入。

原型为未确认的讨论草稿，页面布局、交互和视觉样式未定稿，不直接作为正式前端开发依据。

2026年12月7日：阶段2后台任务服务与阶段3节点检查点已接通真实单节点运行链路。任务可在成功节点保存选定Python/业务状态和文件，确认旧Kernel退出后恢复到新Kernel，继续同一任务；未知外部副作用必须先核对，平台不重放业务代码。入口为 http://192.168.0.24:18767 （任务API）和 http://192.168.0.24:18768/tasks/lab （只读结果查看）。服务器可运行 `python3 services/compute/client.py checkpoint-demo` 验证“保存—释放—恢复—继续”。详见[阶段3操作与支持范围](docs/phase-3/02检查点使用与支持范围.md)、[验收证据](docs/phase-3/03实现与验收记录.md)及[材料对应](docs/phase-3/01需求对应与恢复合同.md)。生产SSO、真实业务连接、多节点高可用和容量仍待后续验收。

- [分阶段实施计划](docs/项目分阶段实施计划.md)
- [阶段0评审入口](docs/phase-0/00阶段0评审入口.md)
- [交互原型](docs/phase-0/prototype/index.html)：可直接在浏览器打开，全部使用模拟数据，无外部依赖；刷新重置。
- [OpenAPI接口草案](docs/phase-0/contracts/openapi.json)
- [环境、配置和待办](docs/phase-0/05环境指标迁移与待确认事项.md)
- [阶段1进展与质量门槛](docs/phase-1/01阶段1进展与质量门槛.md)
- [阶段1验证工程](verification/phase1/README.md)
- [Linux后台运行链路与复现](verification/phase1/runtime/README.md)
- [Jupyter远程运行与恢复验收指南](docs/phase-1/04运行闭环验收指南.md)
- [Linux部署与访问](deploy/README.md)：本机dev开发，服务器Git检出部署。
- [Linux部署验证记录](docs/phase-1/02Linux开发部署记录.md)：当前内网入口、实际验证结果及待验边界。

两人实时共同编辑需求保留，但按最新指示延后实施与验收；原型仅演示界面，已部署的标准JupyterLab仅为技术实验室。当前无历史数据，按新建系统实施。并发、配额及超时采用配置化设计，实际容量及恢复耗时需实测。
