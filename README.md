# GLM Coding Plan 自动抢购工具

每日 10:00 自动抢购 bigmodel.cn 的 GLM Coding 订阅计划（Lite/Pro/Max）。

基于 Playwright 实现，复刻 Tampermonkey 用户脚本的全部逻辑：定时预热 → 极速轮询 → 自动点击购买 → 确认弹窗 → 验证码提醒 → 失败重试。

## 环境要求

- Python 3.11+（通过 [uv](https://docs.astral.sh/uv/) 管理）
- Windows（计划任务功能依赖 `schtasks`）

## 安装

```bash
# 安装依赖
uv sync

# 安装 Chromium 浏览器
uv run playwright install chromium
```

## 使用

### 1. 首次登录（必须）

```bash
uv run python main.py --login
```

浏览器打开后登录 bigmodel.cn 账号，登录完成后关闭浏览器。cookies 自动保存到 `browser_data/`。

### 2. 手动执行一次

```bash
uv run python main.py
```

立即打开浏览器执行抢购流程。

### 3. 常驻等待模式

```bash
uv run python main.py --schedule
```

脚本保持运行，内部计时到 9:59:30 自动开始抢购。适合提前运行或配合计划任务。

### 4. 注册计划任务（推荐）

```bash
uv run python main.py --install-task
```

注册 Windows 计划任务 `GLM-Coding-AutoBuy`，每天 9:58 自动启动脚本（`--schedule` 模式）。

删除任务：

```bash
uv run python main.py --uninstall-task
```

## 配置

编辑 `config.toml`：

```toml
[plan]
target = "Pro"            # 目标套餐: Lite | Pro | Max

[time]
restock_hour = 10         # 补货时间
restock_minute = 0
warm_start_sec = -30      # 预热: 补货前 30 秒
rush_start_sec = -3       # 极速: 补货前 3 秒
window_end_sec = 180      # 窗口结束: 补货后 180 秒
max_retries = 100

[proxy]
enabled = true            # 是否走代理
server = "127.0.0.1:7890" # 代理地址
```

## 验证码

点击购买后会出现腾讯验证码（按顺序点选中文字符）。脚本检测到验证码时会发出蜂鸣声并弹桌面通知提醒你手动操作。完成后脚本自动继续。

## 迁移到新电脑

```bash
# 1. 复制整个 auto_buy/ 文件夹到新电脑

# 2. 安装依赖
uv sync
uv run playwright install chromium

# 3. 修改 config.toml 中的代理地址（如果需要）

# 4. 重新登录
uv run python main.py --login

# 5. 注册计划任务
uv run python main.py --install-task
```
