# MiraiHub 构建与验证

在 Windows x64 项目根目录双击 `build.bat`，或执行：

```powershell
.\build.bat --dry-run
.\build.bat --non-interactive
```

构建会使用当前工作目录的源码，包括未提交改动。`--dry-run` 仅检查工具并显示命令；`--non-interactive` 沿用当前版本，不等待输入。交互模式在 10 秒内未提交输入或直接回车，也沿用当前版本。

新版控制台的正式源码位于 `admin/ui`。EXE/APK 构建都会先运行该目录的 `npm run build`，再收录 `admin/ui/dist`；需要 Node.js 20.19+ 和 npm，首次缺少前端依赖时会运行 `npm ci`。前端构建失败会中止打包，不会继续使用旧页面。`ui-refresh-verification` 下的设计预览副本不作为打包输入。

## 环境

需要 64 位 Python 3.10、JDK 17、Gradle 8.11.1、Android SDK 35 和 Build Tools 35.0.0。优先复用 `.desktop-build`、`build/android-tools/` 和 Gradle 缓存。其他安装位置可显式指定：

```powershell
.\build.bat --jdk C:\Tools\jdk-17 --sdk C:\Tools\android-sdk --gradle C:\Tools\gradle-8.11.1\bin\gradle.bat
```

版本唯一来源是 `desktop/version.json`（以文件为准，当前 `1.8.0`），更新源为 [新仓库](https://github.com/xiaofan6ya/MiraiHub)。需要修改版本时使用 `--version X.Y.Z`，三个部分必须为数字，次版本号和修订号小于 1000。构建不会自动拉取、提交、推送或发布。

## 产物

- Windows：`dist/` 下的 `*-windows-x64.exe` 与对应 `.exe.sha256`。
- macOS：`dist/` 下的 `*-macos-arm64.dmg` / `*-macos-x64.dmg`（挂载后是
  `MiraiHub.app` 加一个 `/Applications` 软链，拖进去即安装）与对应
  `.dmg.sha256`；同一目录还有 `*-macos-<arch>.zip`（内含 `.app`）供桌面端
  自更新匹配，附 `.zip.sha256`。在 macOS 上执行
  `python scripts/build_desktop.py`，图标由 `sips` / `iconutil` 从
  `desktop/assets/app.svg` 生成，镜像用系统自带 `hdiutil`，不需要额外工具。
- Android：`dist/android/` 下的 `*-android-arm64.apk` 与对应 `.apk.sha256`。
- 完整日志：`build/package-logs/`；两端成功后生成 `dist/build-版本号.json`。

安装包前缀统一为 `miraihub`，产品界面和版本资源使用同一名称。

## CI 打包

`.github/workflows/desktop-release.yml` 让 GitHub Actions 按平台各出一份：

- `miraihub-windows-x64`：`*-windows-x64.exe` + `.exe.sha256`（`windows-latest`）
- `miraihub-macos-arm64`：`*-macos-arm64.dmg` + `*-macos-arm64.zip` 及各自 `.sha256`（`macos-15`，Apple Silicon）
- `miraihub-macos-x64`：`*-macos-x64.dmg` + `*-macos-x64.zip` 及各自 `.sha256`（`macos-15-intel`）

macOS 产物架构由 runner 决定（`build_desktop.py` 按 `platform.machine()` 命名），所以任务里会先断言
runner 架构与矩阵一致，再断言 `.app` 内主可执行文件是该架构，挂载 dmg 确认里面有 `MiraiHub.app` 与
`Applications` 软链，并用 `shasum -c` 复核随包发布的校验文件。

`workflow_dispatch` 只上传 artifact、不碰 Release；推 `v*` 标签时会先校验标签与
`desktop/version.json` 一致，再把产物挂到**同名 draft Release**。桌面端
`desktop/updates.py` 按 `miraihub-<版本>-<平台>.<后缀>` 匹配资产，缺哪个平台的文件，
该平台就不会出现在更新里 —— 所以 release job 最后会断言 `windows-x64.exe`、
`macos-arm64.dmg`、`macos-x64.dmg` 三件齐不齐，缺件写进 job summary 并失败。

Release 的建与发分开：

- **CI 只建 draft，永不 publish**（`draft=true`）。发现同名 Release 已不是 draft 时直接失败，
  不会去改已经发布出去的公告。
- 上传只删除并替换**同名资产**，APK 这类不进 `dist/*` 的手工资产不受影响。
- 任一条腿构建失败时 release job 仍然执行（`!cancelled()`），先把成功的资产挂上 draft；
  人工补齐后重跑这一个 job 即可，不必重打整个矩阵。
- 固定顺序：推 tag → CI 建 draft 并上传 → 人工补 Android APK 与公告 → 点 Publish。

Android 签名保存在 `android-signing/`（`release.jks` + `signing.json`）。迁移构建机时备份并恢复这两个文件，不得提交到仓库或随安装包公开。证书指纹登记在 `android/expected-signing-cert.txt`（公钥指纹，可提交）。

签名身份由 `scripts/android_signing.py` 统一管理，**一次生成、长期复用**：

```bash
python scripts/android_signing.py --show     # 看当前身份（首次运行会登记指纹）
python scripts/android_signing.py --verify   # 只校验：指纹不一致退出码 1
python scripts/android_signing.py --rotate   # 显式换钥匙（老用户必须卸载重装）
```

打包时 `scripts/build_android.py` 会：

1. keystore 已存在 → **永不重建**；
2. `signing.json` 在而 `release.jks` 丢了 → **直接中止**（不再用旧密码悄悄生成新私钥）；
3. 指纹与 `android/expected-signing-cert.txt` 不一致 → **直接中止**；
4. 出包后用 `apksigner verify --print-certs` 复核产物证书（无 SDK 时跳过并提示）。

换签名会让老用户 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`，只能卸载 —— 而卸载会带走本地账号库。因此第 2、3 条是硬失败，不允许「先出包再说」。

## 验证

打包前在临时空数据库上检查启动和接口参数。Android 使用 `android/requirements.txt` 的固定版本进行暂存源码启动检查，并执行 lint；这些检查不替代设备安装测试。

```powershell
Get-ChildItem dist\*-windows-x64.exe | Get-FileHash -Algorithm SHA256
Get-ChildItem dist\*.exe.sha256 | Get-Content
Get-ChildItem dist\android\*-android-arm64.apk | Get-FileHash -Algorithm SHA256
Get-ChildItem dist\android\*.apk.sha256 | Get-Content
```

逐一对照摘要与构建清单。实际 EXE 还需在隔离空数据目录运行 `--smoke-test`，确认窗口、自动进入工作台、版本角标及结果 `ok: true`。隔离数据目录参数按当前源码设置，不使用本文中的脱敏占位符。

## 发布

版本与仓库信息由 desktop/version.json 提供。按部署验证、双端构建与产物验证、公告、提交与标签、正式 Release 的顺序完成发布。正式 Release 应包含 EXE、APK 及两个 SHA256 文件；Windows 和 Android 必须分别匹配正确平台包。

### 免交互推送（凭据）

推送和合并 PR 都不需要弹窗、不需要选账号。凭据有四处冗余，任一处可用即可：

| 位置 | 内容 |
|---|---|
| 用户环境变量 `GH_TOKEN` / `GITHUB_TOKEN` | fine-grained PAT（**User** 作用域，新开终端即生效）|
| `~/.dsh/github-token` | 同一 token，`github-triage` / `miraihub-release` 两个 skill 优先读它 |
| Windows 凭据管理器 | 目标 `git:https://github.com`，用户名 `x-access-token` |
| `git config credential.https://github.com.helper` | **空值一行** + `wincred` |

`helper` 的**空值那一行不能删**：它把 system/global 里的 `manager`（Git Credential Manager）从 `github.com` 的助手列表里摘掉。删了就会重新弹「选择账号」窗口。

推之前先确认「不弹窗也能拿到凭据」：

```powershell
$env:GIT_TERMINAL_PROMPT="0"; $env:GCM_INTERACTIVE="never"
"protocol=https`nhost=github.com`n`n" | git credential fill   # 应直接返回 username=x-access-token 与 password
git push origin main                                          # 凭据自动取，不再粘 token
```

`gh` 优先读 `GH_TOKEN`，其次 keyring；`gh auth status` 里 keyring 那条报 invalid 属正常，不影响。

**token 不写进仓库任何文件**：仓库是 public，明文 fine-grained PAT 会被 GitHub secret scanning 直接吊销。要换机器就照上面四处重新落一次，别提交。

公开公告位于 `docs/RELEASE_NOTES_版本号.md`。不要发布内部分析、协议研究、取证资料、私有配置、凭据、签名或构建日志。公开范围见 [迁移约定](docs/PUBLICATION.md)。
