"""
GLM Coding Plan 自动抢购工具 v1.3
===================================
Playwright 版本，复刻 Tampermonkey 用户脚本的全部逻辑。

用法:
  python main.py                  # 立即执行一次抢购
  python main.py --login          # 首次登录（保存 cookies）
  python main.py --schedule       # 常驻等待到抢购窗口自动执行
  python main.py --install-task   # 注册 Windows 计划任务（每天 9:58）
  python main.py --uninstall-task # 删除 Windows 计划任务
"""

import argparse
import asyncio
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from pathlib import Path

# tomllib: Python 3.11+ 内置; 低版本用 tomli
if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore[no-redef]

from playwright.async_api import async_playwright, Page, BrowserContext

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.toml"
BROWSER_DATA_DIR = SCRIPT_DIR / "browser_data"
TASK_NAME = "GLM-Coding-AutoBuy"
TARGET_URL = "https://bigmodel.cn/glm-coding"

# 确保工作目录为脚本所在目录（schtasks 不会自动设置 cwd）
os.chdir(SCRIPT_DIR)

PLAN_IDX = {"Lite": 0, "Pro": 1, "Max": 2}
PLAN_PRICE = {"Lite": 49, "Pro": 149, "Max": 469}

# 北京时间 UTC+8
BJT = timezone(timedelta(hours=8))


@dataclass
class Config:
    target: str = "Pro"
    restock_hour: int = 10
    restock_minute: int = 0
    warm_start_sec: int = -30
    rush_start_sec: int = -3
    window_end_sec: int = 180
    max_retries: int = 100
    proxy_enabled: bool = True
    proxy_server: str = "127.0.0.1:7890"

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        if not path.exists():
            print(f"[WARN] 配置文件不存在: {path}，使用默认配置")
            return cls()
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        plan = raw.get("plan", {})
        time_cfg = raw.get("time", {})
        proxy = raw.get("proxy", {})
        return cls(
            target=plan.get("target", "Pro"),
            restock_hour=time_cfg.get("restock_hour", 10),
            restock_minute=time_cfg.get("restock_minute", 0),
            warm_start_sec=time_cfg.get("warm_start_sec", -30),
            rush_start_sec=time_cfg.get("rush_start_sec", -3),
            window_end_sec=time_cfg.get("window_end_sec", 180),
            max_retries=time_cfg.get("max_retries", 100),
            proxy_enabled=proxy.get("enabled", True),
            proxy_server=proxy.get("server", "127.0.0.1:7890"),
        )


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------


def beijing_now() -> datetime:
    return datetime.now(BJT)


def beijing_day_ms() -> int:
    """当前北京时间距今日 00:00:00 的毫秒数"""
    now = beijing_now()
    return (now.hour * 3600 + now.minute * 60 + now.second) * 1000 + now.microsecond // 1000


def beijing_clock_str() -> str:
    now = beijing_now()
    return f"{now.hour:02d}:{now.minute:02d}:{now.second:02d}"


def ms_until(target_day_ms: int) -> int:
    return target_day_ms - beijing_day_ms()


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------


class State(IntEnum):
    IDLE = 0
    WAITING = 1
    WARM = 2
    RUSH = 3
    BUYING = 4
    CAPTCHA = 5
    DONE = 6
    FAILED = 7


STATE_LABEL = {
    State.IDLE: "初始化",
    State.WAITING: "等待窗口",
    State.WARM: "预热刷新",
    State.RUSH: "极速冲刺",
    State.BUYING: "正在下单",
    State.CAPTCHA: "等待验证码",
    State.DONE: "流程完成",
    State.FAILED: "已结束",
}


# ---------------------------------------------------------------------------
# 日志与通知
# ---------------------------------------------------------------------------


def log(*args, **kwargs):
    print(f"[{beijing_clock_str()}]", *args, flush=True, **kwargs)


def alert_sound():
    """播放提示音（Windows: winsound, 其他平台: 控制台 bell）"""
    try:
        import winsound
        # 连续响3次，引起注意
        for _ in range(3):
            winsound.Beep(1000, 500)  # 1000Hz, 500ms
            time.sleep(0.1)
    except ImportError:
        # 非 Windows
        for _ in range(5):
            print("\a", end="", flush=True)
            time.sleep(0.3)


def desktop_notify(title: str, body: str):
    """弹出桌面通知"""
    try:
        from plyer import notification
        notification.notify(
            title=title,
            message=body,
            app_name="GLM 抢购助手",
            timeout=10,
        )
    except Exception as e:
        log(f"[通知失败] {e}")


def notify(title: str, body: str, sound: bool = False):
    log(f">>> {title}: {body}")
    desktop_notify(title, body)
    if sound:
        alert_sound()


# ---------------------------------------------------------------------------
# 抢购核心逻辑
# ---------------------------------------------------------------------------


class AutoBuyer:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.target_idx = PLAN_IDX.get(cfg.target, 1)
        self.state = State.IDLE
        self.retry_count = 0
        self._buying = False

        # 计算关键时间点（毫秒，相对今日 00:00）
        restock_ms = (cfg.restock_hour * 3600 + cfg.restock_minute * 60) * 1000
        self.restock_ms = restock_ms
        self.warm_start_ms = restock_ms + cfg.warm_start_sec * 1000
        self.rush_start_ms = restock_ms + cfg.rush_start_sec * 1000
        self.window_end_ms = restock_ms + cfg.window_end_sec * 1000

    def set_state(self, s: State):
        if self.state == s:
            return
        log(f"[{STATE_LABEL[self.state]}] -> [{STATE_LABEL[s]}]")
        self.state = s

    def in_active_window(self) -> bool:
        now = beijing_day_ms()
        return self.warm_start_ms <= now <= self.window_end_ms

    # --- DOM helpers ---

    async def get_buy_button(self, page: Page):
        """获取目标套餐的购买按钮"""
        cards = await page.query_selector_all(".package-card")
        if len(cards) <= self.target_idx:
            return None
        return await cards[self.target_idx].query_selector("button.buy-btn")

    async def btn_text(self, btn) -> str:
        if not btn:
            return ""
        return (await btn.text_content() or "").strip()

    async def btn_ready(self, btn) -> bool:
        if not btn:
            return False
        disabled = await btn.get_attribute("disabled")
        cls = await btn.get_attribute("class") or ""
        return disabled is None and "is-disabled" not in cls

    async def btn_sold(self, btn) -> bool:
        return "售罄" in await self.btn_text(btn)

    async def btn_busy(self, btn) -> bool:
        return "抢购人数过多" in await self.btn_text(btn)

    async def btn_buyable(self, btn) -> bool:
        text = await self.btn_text(btn)
        return bool(re.search(r"特惠订阅|开启自动续订", text))

    async def confirm_btn(self, page: Page):
        return await page.query_selector(".el-dialog .continue-btn")

    # --- 验证码检测 ---

    async def captcha_visible(self, page: Page) -> bool:
        selectors = [
            ".tencent-captcha-dy",
            'iframe[src*="turing.captcha"]',
            'iframe[src*="captcha.qcloud"]',
            'iframe[src*="captcha.gtimg"]',
            '[id*="tcaptcha"]',
            '[id*="tencent-captcha"]',
            ".tcaptcha-transform",
        ]
        for sel in selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    return True
            except Exception:
                continue
        # 检查所有 iframe
        iframes = await page.query_selector_all("iframe")
        for iframe in iframes:
            try:
                src = await iframe.get_attribute("src") or ""
                if re.search(r"captcha|tcaptcha|verify", src, re.I) and await iframe.is_visible():
                    return True
            except Exception:
                continue
        return False

    # --- 错误检测 ---

    ERR_PATTERN = re.compile(
        r"网络繁忙|网络异常|请稍后|请刷新|人数过多|已售罄|售卖上限|"
        r"请明日再来|系统繁忙|请求失败|超时|已售完"
    )

    async def detect_error(self, page: Page) -> str | None:
        """检测页面上的错误消息，返回错误描述或 None"""
        # 检查按钮状态
        btn = await self.get_buy_button(page)
        if btn and await self.btn_busy(btn):
            return "按钮: 抢购人数过多"
        if btn:
            text = await self.btn_text(btn)
            if "订阅中" in text:
                return "按钮: 订阅卡住"

        # 检查 el-message / el-notification
        msgs = await page.query_selector_all(".el-message, .el-notification")
        for m in msgs:
            try:
                if not await m.is_visible():
                    continue
                text = await m.text_content() or ""
                if self.ERR_PATTERN.search(text):
                    return f"消息: {text.strip()[:40]}"
            except Exception:
                continue

        # 检查 el-dialog / el-message-box
        dlgs = await page.query_selector_all(".el-dialog, .el-message-box")
        for d in dlgs:
            try:
                if not await d.is_visible():
                    continue
                text = await d.text_content() or ""
                if self.ERR_PATTERN.search(text):
                    # 尝试点击取消/关闭按钮
                    close_btn = await d.query_selector(
                        ".el-button--default, .el-button:not(.el-button--primary):not(.continue-btn)"
                    )
                    if close_btn:
                        await close_btn.click()
                    return f"弹窗: {text.strip()[:40]}"
            except Exception:
                continue

        return None

    # --- 刷新重试 ---

    async def do_reload(self, page: Page, reason: str):
        if not self.in_active_window():
            log("不在活动窗口，跳过刷新")
            return
        if self._buying:
            return
        self.retry_count += 1
        if self.retry_count > self.cfg.max_retries:
            self.set_state(State.DONE)
            notify("已达最大重试", reason)
            return
        delay = random.randint(0, 100) if self.state == State.RUSH else 300
        log(f"reload #{self.retry_count} (delay={delay}ms): {reason}")
        await asyncio.sleep(delay / 1000)
        try:
            await page.reload(wait_until="domcontentloaded", timeout=10000)
            # 等待页面元素就绪
            await page.wait_for_selector(".package-card", timeout=10000)
        except Exception as e:
            log(f"reload 异常: {e}")

    # --- 购买流程 ---

    async def do_buy(self, page: Page):
        if self._buying or not self.in_active_window():
            return
        self._buying = True
        self.set_state(State.BUYING)
        log("=== 开始购买 ===")

        btn = await self.get_buy_button(page)
        if not btn or not await self.btn_ready(btn) or not await self.btn_buyable(btn):
            self._buying = False
            self.set_state(State.RUSH)
            await self.do_reload(page, "按钮状态已变")
            return

        text = await self.btn_text(btn)
        log(f"点击: {text}")
        await btn.click()

        # 等待确认弹窗 (最多 5 秒)
        got_dialog = False
        for _ in range(50):
            await asyncio.sleep(0.1)
            if not self.in_active_window():
                self._buying = False
                return
            err = await self.detect_error(page)
            if err:
                self._buying = False
                self.set_state(State.RUSH)
                await self.do_reload(page, err)
                return
            cfm = await self.confirm_btn(page)
            if cfm and await cfm.is_visible():
                await asyncio.sleep(0.25)
                log("点击确认弹窗")
                await cfm.click()
                notify("已确认", "验证码即将出现，请准备点选文字", sound=True)
                got_dialog = True
                break

        # 等待验证码 (最多 18 秒)
        for _ in range(120):
            await asyncio.sleep(0.15)
            if not self.in_active_window():
                self._buying = False
                return
            err = await self.detect_error(page)
            if err:
                self._buying = False
                self.set_state(State.RUSH)
                await self.do_reload(page, err)
                return
            if await self.captcha_visible(page):
                self.set_state(State.CAPTCHA)
                notify("验证码出现！", "请手动点选文字", sound=True)
                self._buying = False
                await self._watch_captcha_done(page)
                return

        log("未检测到验证码")
        self._buying = False

    async def _watch_captcha_done(self, page: Page):
        """轮询等待验证码消失（用户手动完成）"""
        log("等待验证码完成...")
        while self.in_active_window():
            await asyncio.sleep(0.5)
            if await self.captcha_visible(page):
                continue
            # 验证码已消失
            log("验证码已提交，检查结果...")
            await asyncio.sleep(1.5)
            if not self.in_active_window():
                return
            err = await self.detect_error(page)
            if err:
                log(f"验证码通过但失败: {err}")
                notify("购买失败，重试中", err)
                self.set_state(State.RUSH)
                await self.do_reload(page, err)
                return
            btn = await self.get_buy_button(page)
            if btn and await self.btn_buyable(btn) and await self.btn_ready(btn):
                await self.do_buy(page)
                return
            if btn and await self.btn_sold(btn):
                self.set_state(State.RUSH)
                await self.do_reload(page, "验证码后仍售罄")
                return
            log("结果不明，继续冲刺")
            self.set_state(State.RUSH)
            await self.do_reload(page, "验证码后待确认")
            return

    # --- 主循环 ---

    async def run(self, page: Page):
        """执行完整的抢购流程"""
        target_name = self.cfg.target
        price = PLAN_PRICE.get(target_name, "?")
        log(f"GLM 抢购助手 v1.3 | 目标: {target_name} (¥{price}/月)")
        log(
            f"补货: {self.cfg.restock_hour:02d}:{self.cfg.restock_minute:02d}:00 "
            f"| 预热{self.cfg.warm_start_sec}s | 极速{self.cfg.rush_start_sec}s "
            f"| 结束+{self.cfg.window_end_sec}s"
        )
        log(f"当前: {beijing_clock_str()} | 窗口内: {self.in_active_window()}")

        if self.in_active_window():
            now_ms = beijing_day_ms()
            if now_ms >= self.rush_start_ms:
                await self._rush_loop(page, State.RUSH)
            else:
                await self._rush_loop(page, State.WARM)
        else:
            self.set_state(State.WAITING)
            # 如果还没到窗口，等待
            await self._wait_for_window(page)

    async def _wait_for_window(self, page: Page):
        """等待到预热窗口开始"""
        while True:
            wait_ms = ms_until(self.warm_start_ms)
            if wait_ms <= 0:
                # 可能已经过了今天的窗口，计算明天
                tomorrow_ms = wait_ms + 24 * 3600 * 1000
                if tomorrow_ms > 0:
                    wait_ms = tomorrow_ms
                else:
                    # 已在窗口内
                    break

            wait_sec = wait_ms / 1000
            if wait_sec > 60:
                mins = int(wait_sec // 60)
                log(f"距抢购窗口约 {mins} 分钟，等待中...")
                # 每 30 秒更新一次倒计时
                await asyncio.sleep(min(30, wait_sec - 1))
            elif wait_sec > 5:
                log(f"距预热开始 {int(wait_sec)} 秒")
                await asyncio.sleep(min(5, wait_sec - 0.5))
            elif wait_sec > 0:
                await asyncio.sleep(0.1)
            else:
                break

            # 检查是否进入窗口
            if self.in_active_window():
                break

        now_ms = beijing_day_ms()
        if now_ms >= self.rush_start_ms:
            await self._rush_loop(page, State.RUSH)
        else:
            await self._rush_loop(page, State.WARM)

    async def _rush_loop(self, page: Page, mode: State):
        """预热/极速轮询主循环"""
        log(f"=== 进入 {STATE_LABEL[mode]} ===")
        self.set_state(mode)

        # 窗口结束定时器
        window_remaining = self.window_end_ms - beijing_day_ms()
        if window_remaining > 0:

            async def _stop_at_end():
                await asyncio.sleep(window_remaining / 1000)
                if self.state in (State.RUSH, State.WARM):
                    log("活动窗口结束，停止冲刺")
                    self.set_state(State.WAITING)

            asyncio.create_task(_stop_at_end())

        # 主轮询
        while self.in_active_window():
            if self.state in (State.FAILED, State.CAPTCHA, State.DONE):
                break
            if self._buying:
                await asyncio.sleep(0.1)
                continue

            # WARM -> RUSH 自动过渡：检查时间，就地切换间隔策略
            if mode == State.WARM and beijing_day_ms() >= self.rush_start_ms:
                log("=== 自动切换到极速冲刺 ===")
                self.set_state(State.RUSH)
                mode = State.RUSH

            btn = await self.get_buy_button(page)
            if btn and await self.btn_ready(btn) and await self.btn_buyable(btn):
                log("按钮就绪！")
                await self.do_buy(page)
                continue
            if btn and await self.btn_busy(btn):
                await self.do_reload(page, "人数过多")
                continue

            err = await self.detect_error(page)
            if err:
                await self.do_reload(page, err)
                continue

            # 售罄：在窗口内继续刷新
            if btn and await self.btn_sold(btn):
                since_restock = beijing_day_ms() - self.restock_ms
                if since_restock > 2000:
                    await self.do_reload(page, "补货已过仍售罄")
                    continue

            # 间隔策略
            if mode == State.RUSH:
                interval = random.randint(50, 150) / 1000  # 50-150ms
            else:
                interval = 3.0  # 预热: 每3s

            await asyncio.sleep(interval)

        if self.state not in (State.DONE, State.FAILED, State.CAPTCHA):
            log(f"{STATE_LABEL[mode]} 循环结束")

    async def _auto_switch_to_rush(self, page: Page, delay_ms: int):
        """保留接口但不再使用，过渡逻辑已内联到 _rush_loop"""
        pass


# ---------------------------------------------------------------------------
# 浏览器管理
# ---------------------------------------------------------------------------


async def launch_browser(cfg: Config, login_mode: bool = False) -> tuple:
    """启动持久化浏览器上下文，返回 (playwright_instance, context)"""
    pw = await async_playwright().start()

    proxy_settings = None
    if cfg.proxy_enabled:
        proxy_settings = {"server": f"http://{cfg.proxy_server}"}

    BROWSER_DATA_DIR.mkdir(exist_ok=True)

    context = await pw.chromium.launch_persistent_context(
        user_data_dir=str(BROWSER_DATA_DIR),
        headless=False,
        proxy=proxy_settings,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
        ],
        viewport={"width": 1400, "height": 900},
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
    )
    return pw, context


async def run_login(cfg: Config):
    """登录模式：打开浏览器让用户手动登录"""
    log("=== 登录模式 ===")
    log("请在浏览器中登录 bigmodel.cn 账号")
    log("登录完成后关闭浏览器窗口即可，cookies 会自动保存")

    pw, context = await launch_browser(cfg, login_mode=True)
    page = context.pages[0] if context.pages else await context.new_page()
    await page.goto("https://bigmodel.cn/", wait_until="domcontentloaded")

    # 等待用户关闭浏览器
    try:
        await context.wait_for_event("close", timeout=0)
    except Exception:
        pass

    log("登录完成，cookies 已保存到 browser_data/")
    await pw.stop()


async def run_buy(cfg: Config):
    """执行一次抢购"""
    pw, context = await launch_browser(cfg)
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        log(f"导航到 {TARGET_URL}")
        await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=30000)

        # 等待页面就绪
        try:
            await page.wait_for_selector(".package-card", timeout=15000)
        except Exception:
            log("[WARN] 页面元素加载超时，继续尝试")

        buyer = AutoBuyer(cfg)
        await buyer.run(page)
    finally:
        log("关闭浏览器...")
        await asyncio.sleep(1)
        await context.close()
        await pw.stop()


async def run_schedule(cfg: Config):
    """常驻模式：等待到抢购窗口后自动执行"""
    log("=== 常驻等待模式 ===")

    # 如果已在窗口内，直接开始
    buyer = AutoBuyer(cfg)
    if buyer.in_active_window():
        log("已在抢购窗口内，直接开始")
        await run_buy(cfg)
        return

    # 计算等待时间
    wait_ms = ms_until(buyer.warm_start_ms)
    if wait_ms <= 0:
        # 今天的窗口已过，计算明天
        wait_ms += 24 * 3600 * 1000

    wait_min = wait_ms // 60000
    log(f"距抢购窗口约 {wait_min} 分钟")
    log("脚本将保持运行，到时间自动启动浏览器")

    # 提前 3 分钟启动浏览器（加载页面+登录验证需要时间）
    pre_launch_ms = wait_ms - 3 * 60 * 1000
    if pre_launch_ms > 0:
        await asyncio.sleep(pre_launch_ms / 1000)
        log("提前 3 分钟，启动浏览器加载页面...")

    # 启动浏览器并执行
    await run_buy(cfg)


# ---------------------------------------------------------------------------
# Windows 计划任务
# ---------------------------------------------------------------------------


def get_uv_command() -> str:
    """获取 uv 的完整路径"""
    import shutil
    uv_path = shutil.which("uv")
    return uv_path or "uv"


def install_task(cfg: Config):
    """注册 Windows 计划任务"""
    uv = get_uv_command()
    script_dir = str(SCRIPT_DIR)
    # 每天 9:58 运行
    cmd = (
        f'schtasks /create /tn "{TASK_NAME}" '
        f'/tr "\"{uv}\" run python main.py --schedule" '
        f'/sc daily /st 09:58 /f'
    )
    log(f"注册计划任务: {TASK_NAME}")
    log(f"命令: {cmd}")

    result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if result.returncode == 0:
        log("计划任务注册成功！每天 9:58 自动启动抢购脚本")
        log(f"任务名: {TASK_NAME}")
        log("可通过任务计划程序(Task Scheduler)查看和管理")
    else:
        log(f"注册失败: {result.stderr.strip()}")
        if "拒绝" in result.stderr or "denied" in result.stderr.lower():
            log("请以管理员身份运行此命令")


def uninstall_task():
    """删除 Windows 计划任务"""
    cmd = f'schtasks /delete /tn "{TASK_NAME}" /f'
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if result.returncode == 0:
        log(f"计划任务 {TASK_NAME} 已删除")
    else:
        log(f"删除失败: {result.stderr.strip()}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cli():
    parser = argparse.ArgumentParser(
        description="GLM Coding Plan 自动抢购工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python main.py                  立即执行一次抢购
  python main.py --login          首次登录（保存 cookies）
  python main.py --schedule       常驻等待到抢购窗口自动执行
  python main.py --install-task   注册 Windows 计划任务
  python main.py --uninstall-task 删除 Windows 计划任务
        """,
    )
    parser.add_argument("--login", action="store_true", help="登录模式：打开浏览器手动登录")
    parser.add_argument("--schedule", action="store_true", help="常驻等待模式：等到抢购窗口自动执行")
    parser.add_argument("--install-task", action="store_true", help="注册 Windows 计划任务（每天 9:58）")
    parser.add_argument("--uninstall-task", action="store_true", help="删除 Windows 计划任务")

    args = parser.parse_args()
    cfg = Config.load()

    log(f"配置加载完成 | 目标: {cfg.target} | 代理: {'ON' if cfg.proxy_enabled else 'OFF'}")

    if args.install_task:
        install_task(cfg)
        return
    if args.uninstall_task:
        uninstall_task()
        return

    if args.login:
        asyncio.run(run_login(cfg))
    elif args.schedule:
        asyncio.run(run_schedule(cfg))
    else:
        asyncio.run(run_buy(cfg))


if __name__ == "__main__":
    cli()
