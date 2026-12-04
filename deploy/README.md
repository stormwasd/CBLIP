# Linux内网开发验证部署

源码仓库：https://github.com/stormwasd/CBLIP 。开发机为Windows；开发分支dev；main保留初始基线，后续通过评审合并。Linux部署检出位于/home/lhj/Work/LLM/CBLIP，跟踪origin/dev，不在服务器上直接修改已跟踪源文件。

## 当前访问范围

- `http://192.168.0.24:18764/`：部署入口。
- `/prototype/`：未确认的模拟交互草稿。
- `/jupyter/lab/tree/collaboration.ipynb`：真实JupyterLab/Python和实时协作，需要独立实验室密码。

这是内网开发验证环境；原型未定稿，没有正式业务中台API、业务SSO或生产HA。当前同一实验室密码供授权验证人员使用，不等同于两名独立SSO用户的隔离验收。LAN HTTP未配置TLS，不作为公网入口。

## 首次部署

服务器需要Docker Engine、Compose v2、Git和可用磁盘。命令由服务器用户lhj执行：

```bash
cd /home/lhj/Work/LLM
git clone --branch dev https://github.com/stormwasd/CBLIP.git CBLIP
cd CBLIP
bash deploy/update.sh
```

脚本只管理Compose项目cblip。不清理其他Docker镜像/容器，不修改daemon或系统防火墙。端口冲突应先修改私有.deploy/compose.env，不能停止其他项目。

首次启动生成独立随机密码，明文只保存在服务器.deploy/access.json，权限600；Jupyter实际使用Argon2哈希。SSH密码不参与应用配置，也不存入Git。查看实验室密码：

```bash
python3 -c 'import json; print(json.load(open(".deploy/access.json"))["password"])'
```

运行目录.deploy不进入Git；workspace保存Notebook、state保存协作状态和会话密钥。备份应同时考虑这两部分，避免只备份Notebook而忽略尚未落盘的协作更新。

若Docker Hub不可达，可以在.deploy/compose.env配置CBLIP_WEB_IMAGE，使用官方镜像镜像源及固定digest。当前服务器使用public.ecr.aws/docker/library/nginx官方镜像源，版本1.28-alpine；不得通过任意第三方同名镜像绕过下载问题。

## 后续更新与运维

本机在dev提交并push后，服务器运行`bash deploy/update.sh`。脚本检查服务器dev分支、拒绝覆盖已有跟踪文件修改、仅快进更新，按Git提交标记镜像并等待健康检查。它是手动发布流程，没有每次push自动部署。

服务器无法直连GitHub时，可以从已经push的本机dev生成Git bundle，安全传到服务器.deploy目录，再运行`bash deploy/update.sh --bundle .deploy/cblip-dev.bundle <已push的完整提交号>`。脚本校验bundle和期望提交，仍只快进，不更改origin地址。GitHub可访问后恢复正常fetch流程。传输的是完整Git提交，不是服务器手改源码。

```bash
cd /home/lhj/Work/LLM/CBLIP
set -a
source .deploy/release.env
set +a
docker compose --env-file .deploy/compose.env -f deploy/compose.yaml ps
docker compose --env-file .deploy/compose.env -f deploy/compose.yaml logs --tail 100
```

镜像使用Git提交标签，当前启动版本记录在.deploy/deployed-commit。回退前核对旧镜像、代码和协作数据兼容性，备份.deploy/workspace与.deploy/state，再检出已验证dev提交或从本机提交revert；不使用reset覆盖用户数据，也不使用`down -v`。

## 可靠性与容量边界

容器配置了重启策略、健康检查、日志滚动、CPU/内存/PID限制；Jupyter非root运行，不挂载Docker socket或服务器工作目录，终端入口关闭。运行数据持久化，更新不删除Notebook。

Nginx使用Docker内部DNS动态解析实验室服务，避免实验室容器重建换IP后仍代理到旧地址。验证脚本为每次运行创建独立Notebook和独立工作区，不覆盖用户打开的协作文档，也不误操作恢复的旧标签页。

每次发布会受控重建本项目两个容器，确保Git更新后的绑定配置文件也被重新挂载；持久化目录保留。当前单实例开发部署在发布期间有短暂中断，不承诺滚动更新零停机。

上述配置提升部署可维护性，不构成多节点高可用。Web入口和实验室仍为单实例；服务器宕机没有自动跨节点接管。EG/K8s、多租户权限、生产容量和真实设备恢复仍按阶段计划验证。

镜像构建使用固定Python基镜像digest和requirements-linux.lock.txt完整Linux依赖锁。requirements-lab.txt记录顶层意图，升级依赖后须重新验证并更新完整锁。容器环境显式清空继承代理，健康检查直接访问本机，避免服务器Docker客户端的代理注入破坏内部访问。

## 部署验证

检查入口、原型、登录、匿名API拒绝；登录后用两个独立浏览器会话确认真实修改同步，并执行样例代码。检查保存及容器重建后的持久化。可复用verify_remote.cjs与HTTP smoke脚本，结果记录在部署证据中，不覆盖旧阶段本机测试事实。
