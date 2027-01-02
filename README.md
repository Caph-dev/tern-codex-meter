# Codex Meter

在 [Tern](https://github.com/stencil-hq/tern) 状态栏查看 Codex **本周已用比例**和**距下次重置的时间**。例如 `32%  3d8h` 表示已用 32%，距离重置还有 3 天 8 小时。

<img src="./screenshot.png" alt="Codex Meter 展开的周额度、Token 明细、最近 7 天用量和 Reset Bank" width="311">

## 安装

需要 Tern、Git、Python 3.9+（Windows 使用 `python.exe`，其他平台使用 `python3`）和 [Oh My Pi (OMP)](https://github.com/can1357/oh-my-pi)。插件优先使用 Windows 和 macOS 上 Tern 管理的 OMP，否则从 `PATH` 查找 `omp`。

1. 在 OMP 登录 Codex，运行 `omp usage --provider openai-codex --redact`，确认能看到一个账号的周额度和重置时间。
2. 安装插件：

   ```sh
   tern plugin install https://github.com/Caph-dev/tern-codex-meter.git
   ```

3. 在 Tern 状态栏编辑器中添加 **Codex**。点击组件展开卡片；每分钟自动更新，也可以点「刷新」。

## 如何读卡片

- **7d**：账号周额度及本地重置时间。箭头比较本周期至今的平均消耗速度与剩余额度能维持到重置的速度。`↑` 表示偏快，`↓` 表示偏慢。
- **本周期 Token**：默认只统计本机 `~/.omp/agent/sessions` 中该账号的 Codex 助手回复，按响应标识去重。开启同步后显示各设备已上报的合计。其他客户端以及未记录为助手回复的调用不计入。
- **缓存命中率**：缓存读取量 ÷（缓存读取量 + 非缓存输入量）。
- **已用 / 推算总额**：按 OMP 记录的费用和账号已用比例推算，并非官方账单。记录缺价时不推算总额。
- **最近 7 天**：始终按本机自然日汇总，包含今天，可能跨越本次周额度的重置时间。服务器按 UTC 日收集快照，不能准确还原本地自然日。

## 跨设备同步（可选）

先部署自己的 [Tern Meter Sync](https://github.com/Caph-dev/tern-meter-sync)。默认不连接同步服务。要开启，请在每台电脑的私密终端中用相同的服务地址运行下列命令，将 `meter.example.com` 换成你的域名：

**Windows PowerShell**

```powershell
python.exe -I -B -X utf8 "$env:APPDATA\Tern\plugins\codex-meter\sync.py" https://meter.example.com
```

**macOS**（在本插件目录运行）

```sh
python3 -I -B -X utf8 sync.py https://meter.example.com
```

按提示粘贴服务的配对密钥（不回显），不要使用 OpenAI 密钥。仅支持 HTTPS 或本机隧道（例如 `http://127.0.0.1:8787`）。验证通过后密钥保存在个人目录 `~/.tern-meter-sync/config.json`，为明文文件，请妥善保管。重新运行可更换地址或密钥。将命令末尾的地址改为 `off` 可关闭同步并移除本机密钥，不删除服务端数据。

- 刷新或等一分钟，查看「本周期 Token」右侧的同步状态。设备数只计算本周期上报过用量的设备。各设备使用相同的 Codex 账号和工作区，不需要手动填写设备 ID。
- 先升级同步服务，再更新所有设备的插件。服务端会校准同账号、同工作区前后 60 秒内的重置时间差。插件按确认的时间统计并补传，不会把两个时间下的同日累计值相加。旧服务未提供校准时间时，仍按 OMP 原时间同步。用 Reset Bank 主动重置时，会单独登记新周期。
- 首次同步上传本周期每天的累计 Token 分类、请求数、缺价数和费用，以及账号与工作区的哈希、随机设备标识、周期结束时间、UTC 日期和版本号。不上传邮箱、对话、响应 ID 或 OMP 凭据。
- 网络超时、断连或服务暂时不可用时，插件会在本次刷新时间允许时自动重试一次。密钥失效、证书验证失败或版本冲突会直接提示，不重复请求。
- 同步失败时，卡片显示原因，优先保留同一服务、账号、工作区和周期上次同步成功的合计，标明「缓存」、设备数和本地时间。没有对应缓存时才显示本机统计。缓存不包含之后新增的用量，最近 7 天和今日消耗仍按本机记录更新。
- 同步恢复后自动补传并更新合计。失败期间暂停推算总额；正常时只对已上报的费用使用一次官方比例，另一台设备尚未刷新或离线时，估算可能偏低。
- **不要在设备间复制 OMP 会话或 `~/.tern-meter-sync/`，也不要在周期内删除其中的 `codex.sqlite`**。它保存本机设备标识和待传快照；服务端不会对不同设备的相同会话去重。

多个窗口或插件重载同时查询时，只执行一次查询。自动刷新可复用 15 秒内的结果，点击「刷新」可跳过。状态栏另存本周期最近一次成功的额度比例、颜色和重置时间，重载时先显示额度，再后台刷新。查询失败时标记旧数据，退出登录、周期结束或执行重置后不复用。缓存不保存邮箱或重置凭据。重置必须实时核对，若有查询正在进行则不执行，也不会自动重试。

## Reset Bank

「重置」先进入确认状态，15 秒内点击「确认消耗 1 次」才会通过 OMP 提交。可以取消或等待确认超时。

> **确认会消耗一次重置机会，当前剩余额度不结转。** 如果提示结果未确认，先刷新核对新周期和可用次数，不要重复提交。

## 排查与更新

用 `tern plugin list` 检查插件状态。若只有额度没有 Token，检查本机 OMP 会话目录和账号是否匹配。若显示旧数据，请先检查上面的 `omp usage` 命令。

```sh
tern plugin install https://github.com/Caph-dev/tern-codex-meter.git --force
```

插件只使用 Python 标准库。登录凭据由 OMP 管理；插件在 Tern 数据目录缓存统计索引，不保存对话正文。卡片会显示完整邮箱，分享截图前请注意遮挡。

[查看其他 Tern 插件](https://github.com/Caph-dev/tern-plugins)
