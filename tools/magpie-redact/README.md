# 星驰本地脱敏程序

此程序可选。其他平台和未配置 Magpie 的安装无需 Go。程序从标准输入读取明文请求，在本机完成替换，再通过标准输出返回结果。请只把 `XINGCHI_MAGPIE_BIN` 指向自己构建、由管理员控制的绝对路径，勿将标准输入输出重定向到日志。

每个网关进程按用户、会话和脱敏策略隔离子进程，映射只保存在内存中。重启或回收进程后，依赖旧映射的请求需要重新提供上下文。试用和配置校验使用独立的临时进程。已启用的请求在程序不可用时会失败。

## 构建和验证

在本目录执行以下命令。依赖要求 Go 1.26.0 或更高版本。已使用 Go 1.26.12 验证，复现时请使用相同的工具链、目标系统、架构及参数。

```sh
export CGO_ENABLED=0 GOTOOLCHAIN=local GOWORK=off
go mod download golang.org/x/net
go mod verify
go test -mod=readonly ./...
go vet -mod=readonly ./...
go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w' -o magpie-redact .
```

Windows PowerShell 使用以下命令。

```powershell
$env:CGO_ENABLED = '0'
$env:GOTOOLCHAIN = 'local'
$env:GOWORK = 'off'
go mod download golang.org/x/net
go mod verify
go test -mod=readonly ./...
go vet -mod=readonly ./...
go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w' -o magpie-redact.exe .
```

首次获取依赖需要可用的 Go 模块源。离线构建时，预先从可信缓存复制 `go env GOMODCACHE` 下的 `cache/download/golang.org/x/net/@v/v0.65.0.{info,mod,zip}` 三个文件到相同的相对路径，设置 `GOPROXY=off` 后执行上述命令。Go 根据 [go.sum](go.sum) 验证模块。运行时无需 Go、模块缓存或联网下载。

将 `MIRAIHUB_TEST_MAGPIE` 设为程序的绝对路径，在仓库根目录运行 `python -m pytest tests/test_xingchi_magpie_worker.py tests/test_xingchi_magpie.py`。测试使用合成请求和本地模拟的上游。未指定程序时，来源校验、管道错误和默认行为测试仍可运行。

## 来源和分发

[upstream.json](upstream.json) 列出固定提交及每个原始文件的 Git blob ID。这里保留了 Magpie 的四个内部包及其嵌入词表。独立的 Go 模块保留上游模块路径，以满足 Go 对 `internal` 包的导入限制。命令入口和管道协议由 MiraiHub 实现。唯一外部模块为 `golang.org/x/net`，只使用其中的 `publicsuffix` 包。

分发程序时请保留 [MiraiHub 许可](../../LICENSE)、[Magpie 许可](LICENSE) 和 [第三方声明](THIRD_PARTY_NOTICES)。
