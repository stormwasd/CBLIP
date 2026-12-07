# 本地API合同与验收

GPU自动发现扩展：`specs/research-gpu.openapi.json`与`collections/gpu-discovery`保存身份受控的资源查询合同。使用同一私有research.environment.json运行，覆盖匿名403、实际调度名额/快照及算术、无租户Pod/卷信息泄漏、普通身份不能选择他人视图；3请求6断言。真实GPU占用、并发、配额、采集器副本替换/全部故障和CPU回退由verification/phase6/verify_gpu_discovery.py验证；不能仅凭HTTP200宣称实际分配成功。结果在verification/phase6/evidence/gpu-discovery，零资源真实API、Windows/Linux单元和实际Notebook证据分别保存。

阶段6的`collections/research`保存原生Hub/Lab授权、私人空间读取和实际运行规格检查，CPU/GPU环境各6请求9断言通过。私有环境只从浏览器验收的Cookie状态生成，包含base_url、folder、expected_profile（cpu或gpu）、user_cookie/user_xsrf和hub_cookie/hub_xsrf，放忽略目录。命令：`postman collection run postman/collections/research -e 私有environment路径 --no-report-events`。匿名身份拒绝、本人文件与Notebook可读可写、本人Kernel数量、明确的运行规格及他人身份403/404不可见，与真实GPU计算、存储写满、Pod/浏览器/撤权故障分别验证。查看器优化后的task-viewer仍通过8请求9断言。证据在verification/phase6/evidence，不上传云工作区。

阶段2机器合同：specs/compute.openapi.json。阶段0完整接口草案保留在docs/phase-0/contracts，未实现接口不能当作已部署服务。

collections/compute-api由该合同生成初稿后收敛成8个可复跑请求，覆盖身份、项目作用域、Notebook/任务创建、执行接收、重复key、冲突及异步取消。完整的实际执行、重启/崩溃、状态核对由services/compute/tests/verify_live.py补充；仅collection成功不证明Worker或Kernel运行。

```powershell
postman spec lint postman/specs/compute.openapi.json --issueType=syntax
postman collection lint postman/collections/compute-api
postman collection run postman/collections/compute-api `
  -e verification/phase1/.runtime/compute.environment.yaml --no-report-events
```

environment需要base_url、service_token、run_key；expected_subject默认service-a，本地独立MySQL验证使用test-a。Token文件和environment放忽略目录，不提交。每轮使用新的run_key；原key内容必须保持一致，不能换代码后沿用旧key。

CLI1.74.0的init已登记本地资源但未创建云工作区，生成的workspace.id为空会导致其自身workspace lint失败，因此没有保留这个无效云绑定文件。上面命令均直接使用本地路径，不依赖workspace.id。组织搜索、Owner查询、云治理lint及云报告未执行；OpenAPI语法lint和独立openapi-spec-validator校验通过。没有上传凭据或项目材料到Postman工作区。

上游模拟见simulations/compute-upstream：真实Jupyter HTTP适配器请求本地Postman模拟，GET503进入读取不可用，POST502进入变更结果未知，不自动重复创建会话。模拟日志确认两条请求各发送一次。它不证明真实Jupyter在错误前有没有创建资源。

2026年12月7日真实Linux验收：compute-api为8请求/16断言通过；task-viewer为8请求/9断言通过，报告位于verification/phase2/evidence/postman-linux-api.txt和postman-linux-viewer.txt。查看器集合使用verify_viewer.cjs通过CBLIP_VIEWER_ENV_FILE导出的私有cookie环境，覆盖同一Notebook、CSV原始下载、两种符号链接拒绝、有效CSRF下写入/Kernel/会话拒绝和动态导出拒绝。Cookie环境放忽略目录，不上传云端。Postman检查与真实Worker崩溃、执行超时及Kernel关闭确认的完整验收分别记录，不能互相替代。

阶段3合同已扩展保存/策略/释放/重启/恢复，集合checkpoints针对真实已完成任务验证元数据及授权、历史和路径边界，8请求/13断言通过；compute-api新增当前环境发现，9请求/18断言通过。最终报告在verification/phase3/evidence；完整运行/故障、文件回退和双副本检查单独保存。每次运行compute-api必须使用新run_key，不能沿用旧发布测试的幂等key却改变环境请求内容；幂等冲突是预期保护。

阶段5扩展Kernel列表/详情、runtime-context、项目recycle-rule和recycle-records；集合`recycling`使用`verify_recycling_live.py`留下的已完成样例，9请求/14断言通过。私有environment需要base_url、service_token、project_b_token、reader_token、run_key、task_id、record_id；task_id和record_id来自真实回收报告，所有Token只从忽略目录读取。命令为`postman collection run postman/collections/recycling -e 私有environment路径 --no-report-events`。该集合验证匿名/项目/动作边界、版本冲突和真实记录；完整自动回收、规则撤销、保存失败和SIGKILL由独立Linux故障脚本验证，不能只凭HTTP状态推定释放成功。证据在`verification/phase5/evidence`，未上传云报告。
