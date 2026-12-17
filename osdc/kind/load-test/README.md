# 用独立 kind 集群验证上游 Load Test 日志

这里验证 `ci-infra/osdc/integration-tests/load-test/scripts/python/load_test_monitor.py` 对真实 GitHub Actions 任务的监控。每次执行都从 `OSDC_UPSTREAM` 导入上游的 `generate_workflow()` 和 `wait_for_load_test()`。测试适配器 [kind_load_monitor.py](scripts/python/kind_load_monitor.py) 将监控目标临时指向 `kuring/ci-infra`，在退出时恢复。分支的采样、告警、超时快照与最终结果采集代码均直接执行。切换受测版本只需更新上游 checkout 并重新执行命令。上游接口、命名或日志契约改变时再调整断言。

| 资源 | 配置 |
| --- | --- |
| 集群与 context | `osdc-load-local` / `kind-osdc-load-local` |
| 节点 | 1 个控制平面，2 个带 `node-fleet=kind-load` 的 Worker |
| ARC | `arc-systems`、`arc-runners`，Scale Set 为 `osdc-kind-load`，min=0，max=3 |
| 本地状态 | `.state/load-test/` 内的 kubeconfig、操作锁、Helm 缓存、恢复记录和分场景证据 |
| 临时 GitHub 资源 | `kuring/ci-infra` 下的 `osdc-load-test-kind-<随机 ID>` 分支、PR 和工作流 |

无需启动 drain 或 slow-tests 集群。这里不部署 Compactor、Janitor 或 Karpenter。宿主机的内存、磁盘和网络仍由多个 Docker 容器共享。同一个 GitHub 仓库同时只注册一套同名 Scale Set。

## 准备

以下命令在 `ci-infra-test/osdc/kind` 下执行。要求 Docker、kind、kubectl、Helm、just、uv、gh 可用，节点能访问 GitHub 和镜像仓库。测试机需要容纳 3 个 Runner、3 个工作负载 Pod 和集群控制组件。先核对当前已有集群和可用资源。

```bash
cd /Users/kuring/github/kuring/ci-infra-test/osdc/kind
export OSDC_UPSTREAM=/Users/kuring/github/pytorch/ci-infra/osdc
export OSDC_KIND_ARC_PUBLIC_IMAGES=true
command -v docker kind kubectl helm just uv gh
kind get clusters
git -C "$OSDC_UPSTREAM" status -sb
just kind-load-unit
```

在 ECS 使用该机上的绝对路径。新终端中重新设置这两个环境变量即可。uv 使用上游锁文件。可额外设置 `UV_PROJECT_ENVIRONMENT` 和 `UV_CACHE_DIR` 指向专用环境。公开镜像选项仅切换镜像来源，版本沿用现有 kind 配置。离线复用 chart 时把现有同版本的两个 chart 目录放在 `.state/load-test/charts/`，安装前会校验版本。

准备仅用于 `kuring/ci-infra` 的细粒度 PAT，权限要求见 [kind 凭证说明](../README.md)。需要能注册 ARC、创建工作流及 PR、查询和取消 Actions 任务、删除临时分支。优先用 `KIND_LOAD_TOKEN_FILE` 指向权限为 600 的普通文件，也兼容 `GH_TOKEN` 或 `.state/github-token`。不要将 PAT 或 kubeconfig 写入 Git。

```bash
export KIND_LOAD_TOKEN_FILE="$PWD/.state/github-token"
just kind-load-create
just kind-load-guard
just kind-load-install-arc
kubectl --kubeconfig .state/load-test/kubeconfig --context kind-osdc-load-local get pods -n arc-systems
```

创建入口复用已有同名集群，检查 context、节点名称、归属标签及 Ready 状态。安装入口在专用集群中创建控制器和 Scale Set，并等待 Listener Ready。仅修改上游监控 Python 文件时可直接复用已就绪的环境。

## 运行与判定

```bash
just kind-load-test all
```

也可单独运行表内任一命令。每次创建新的临时 PR，矩阵最多并行 3 个 Job。每个 Job 保留上游架构检查、元数据输出，使用固定耗时的工作负载代替拉取整个 PyTorch 仓库。实际耗时还包括镜像拉取、Runner 启动、GitHub 分配及轮询。

| 命令 | 工作负载 | 通过条件 |
| --- | --- | --- |
| `just kind-load-test normal` | 12 个 Job，各 50 秒，监控 20 分钟 | 观察到运行中和部分完成，最终 12 个成功，逐项匹配上游采集结果 |
| `just kind-load-test stall` | 3 个 Job，各 780 秒，单 Job 限制 20 分钟，监控 25 分钟 | 10 分钟无新增完成后只告警一次，列出 Runner 和未完成任务，最终全部成功 |
| `just kind-load-test timeout` | 6 个 Job，各 480 秒，监控 5 分钟 | 确认超时时仍有任务运行，日志包含最后一次采样的年龄与 Runner，随后取消工作流并验证结论 |
| `just kind-load-test failure` | 6 个 Job，索引 1 执行指定的失败步骤，其他各 155 秒，监控 15 分钟 | 进度记录 failure=1，指定步骤确实失败，其余 5 个成功，最终采集与 GitHub 一致 |

上游在受测分支每 30 秒查询 Workflow，运行时每 120 秒抓取 Jobs API。每个场景都核对统计总数，并用 kind 的 Pod 和调度事件检查 GitHub 返回的 Runner 名称。超时前获取的 Jobs API 快照和取消后的 GitHub 结论分开保留。后两个场景的 GitHub 结论预期分别为 `cancelled` 和 `failure`，以测试报告的 `passed` 字段判定。任一断言或清理失败都会导致命令非零退出，`all` 会停止，可单独重跑。

## 证据与清理

每次运行在 `.state/load-test/<场景>-<随机 ID>/` 写入 `workflow.yaml`、`monitor.log` 和 `report.json`，保留历史运行。报告包含实际加载的上游文件路径及 SHA-256、GitHub 运行链接、Job 详情、Runner 节点、上游返回值和清理结果。日志以实际采样为准，不能把未观测到的任务算作排队任务。受控长任务验证停滞诊断，不足以确定历史排队故障的根因，也不验证共享 AWS staging 的扩容、GPU 或 400 任务规模。

```bash
tail -f "$(ls -t .state/load-test/*/monitor.log | head -1)"
# 另开终端查看结果
jq '{scenario,passed,run_url,source,cleanup:.github.cleanup_complete,error}' .state/load-test/*/report.json
```

每个场景结束时自动取消尚未结束的运行、关闭临时 PR 并删除临时分支。若进程中断，保留 `.state/load-test/github-run.json`，执行以下恢复命令。它会重新检查仓库、分支和提交，拒绝清理归属不符的资源。不要在尚有未清理任务时删除状态文件。

```bash
just kind-load-cleanup-github
```

完成全部验证且无需复用时执行 `just kind-load-delete`，先卸载专用 Scale Set，再删除该 kind 集群。历史报告保留。
