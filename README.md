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
- **本周期 Token**：读取 `~/.omp/agent/sessions` 中该账号的 Codex 助手回复，按响应标识去重。其他设备、其他客户端以及未记录为助手回复的调用不计入。
- **缓存命中率**：缓存读取量 ÷（缓存读取量 + 非缓存输入量）。
- **已用 / 推算总额**：按 OMP 记录的费用和账号已用比例推算，并非官方账单。记录缺价时不推算总额。
- **最近 7 天**：按本地自然日汇总，包含今天，可能跨越本次周额度的重置时间。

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
