# 本地API合同与验收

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

上游模拟见simulations/compute-upstream：真实Jupyter HTTP适配器请求本地Postman模拟，GET503进入读取不可用，POST502进入变更结果未知，不自动重复创建会话。模拟日志确认两条请求各发送一次。它不证明真实Jupyter在错误前有没有创建资源；Linux真实链路验收仍单独待验。
