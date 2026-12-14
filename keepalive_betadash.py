#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
betadash.lunes.host 定期访问 / 保活脚本（本地与 GitHub Actions 通用）

设计
----
1. 15 天周期由脚本自己判定（状态文件记录"上次成功访问时间"），
   调度器每天触发也不会重复请求，关机/漏跑几天后周期依然准确。
   GitHub Actions 上把状态文件提交回仓库即可持久化（runner 每次都是全新的）。
2. 失败自动重试（指数退避），超时保护，模拟浏览器 UA（裸 UA 易被 Cloudflare 拦）。
3. 退出码：0 = 成功或按规则跳过，1 = 本次访问失败（可用于告警）。
4. 输出末行带 RESULT=success|skipped|failed，方便 CI 解析；
   检测到 GITHUB_STEP_SUMMARY 时自动写一份运行摘要。

认证方式（默认 --engine auto，按优先级自动选择）
-----------------------------------------------
  1. 配了 Cookie（--cookie / KEEPALIVE_COOKIE）
       → http 引擎，直接带 Cookie 请求目标页。最快（1~3s），依赖最少。
         这就是浏览器登录后发的那份会话，不涉及密码；
         缺点是会过期，落地页被打回 /login 时脚本判 RESULT=unauth 并提示更新。
  2. 没配 Cookie、但配了账号密码（KEEPALIVE_LOGIN + KEEPALIVE_PASSWORD）
       → browser 引擎：Playwright 启动真实 Chromium 打开登录页，主动点
         Turnstile 复选框，通过后提交表单，再访问目标页。
  3. 两者都没有
       → http 引擎直接请求；目标页需要登录时会判 RESULT=unauth 并给出配置提示。

  显式指定 --engine http|browser 可覆盖上面的自动选择。

用法
----
    python keepalive_betadash.py                          # 未满 15 天则跳过
    python keepalive_betadash.py --force                  # 忽略周期，立即访问
    python keepalive_betadash.py --interval 7             # 周期改为 7 天
    python keepalive_betadash.py --state-file state/last_run.txt --no-log
    KEEPALIVE_COOKIE="session=abc; remember_web_59ba=def" python keepalive_betadash.py
    python keepalive_betadash.py --engine browser --headed  # 强制走浏览器
    KEEPALIVE_LOGIN=a@b.com KEEPALIVE_PASSWORD=xxx python keepalive_betadash.py

注意：目标 /servers/99764 需要登录，未认证时会被 302 到 /login 并返回 200。
默认语义是严格的：被重定向到登录页即判失败（RESULT=unauth，退出码 1），
除非显式加 --allow-login-redirect。

⚠ 该站登录页启用了 Cloudflare Turnstile 人机验证（实测确认）：
  纯 HTTP 提交账号密码必然拿不到令牌，会返回 RESULT=captcha 并判失败。
  所以自动选择里只有 Cookie 才会走 http；账号密码一律走真实浏览器。

依赖：仅标准库，无需 pip install（仅 browser 引擎需要 playwright）。
"""

import argparse
import datetime as dt
import http.cookiejar
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

DEFAULT_URL = "https://betadash.lunes.host/servers/99764"
DEFAULT_INTERVAL_DAYS = 15
TIMEOUT = 30
MAX_RETRIES = 4

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE = os.path.join(BASE_DIR, ".keepalive_last_run")
DEFAULT_LOG = os.path.join(BASE_DIR, "keepalive.log")
LOG_MAX_BYTES = 1024 * 1024  # 1MB
TS_FMT = "%Y-%m-%d %H:%M:%S"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Connection": "close",
}

# 运行时配置，main() 里按参数填充
CFG = {"log_file": DEFAULT_LOG, "state_file": DEFAULT_STATE}


def setup_stdout():
    """Windows 控制台默认 GBK，避免中文输出报 UnicodeEncodeError。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def now_str():
    return dt.datetime.now().strftime(TS_FMT)


def rotate_log():
    path = CFG["log_file"]
    try:
        if os.path.exists(path) and os.path.getsize(path) > LOG_MAX_BYTES:
            backup = path + ".1"
            if os.path.exists(backup):
                os.remove(backup)
            os.replace(path, backup)
    except OSError:
        pass


def log(msg):
    line = "[{}] {}".format(now_str(), msg)
    print(line, flush=True)
    path = CFG["log_file"]
    if not path:
        return
    try:
        rotate_log()
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        print("[{}] 写日志失败: {}".format(now_str(), e), file=sys.stderr)


def summary(markdown):
    """GitHub Actions 运行时把摘要写进 $GITHUB_STEP_SUMMARY。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(markdown + "\n")
    except OSError as e:
        print("[{}] 写运行摘要失败: {}".format(now_str(), e), file=sys.stderr)


def read_last_run():
    """返回上次成功访问的 datetime，读不到则返回 None。"""
    try:
        with open(CFG["state_file"], "r", encoding="utf-8") as f:
            return dt.datetime.strptime(f.read().strip(), TS_FMT)
    except (OSError, ValueError):
        return None


def write_last_run(when=None):
    when = when or dt.datetime.now()
    path = CFG["state_file"]
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(when.strftime(TS_FMT))
        return True
    except OSError as e:
        log("写状态文件失败: {}".format(e))
        return False


def should_run(interval_days):
    """距上次成功访问是否已满 interval_days 天。返回 (bool, 说明)。"""
    last = read_last_run()
    if last is None:
        return True, "无历史记录，按首次执行处理"
    elapsed = dt.datetime.now() - last
    if elapsed.days >= interval_days:
        return True, "距上次访问已 {} 天（状态时间 {}），达到 {} 天周期".format(
            elapsed.days, last.strftime(TS_FMT), interval_days
        )
    remain = dt.timedelta(days=interval_days) - elapsed
    return False, "距上次访问仅 {} 天，还需约 {:.1f} 天".format(
        elapsed.days, remain.total_seconds() / 86400
    )


def fetch_once(url, cookie=None, opener=None):
    """访问目标页，返回 (ok, status, detail, final_url)。

    final_url 用于识别"被重定向到登录页"：目标需要登录时服务端会 302 到 /login，
    登录页本身返回 200，只看状态码会误判为成功。
    """
    opener = opener or urllib.request.build_opener()
    extra = {"Cookie": cookie} if cookie else None
    ok, status, body, final_url = http_fetch(opener, url, extra_headers=extra)

    if status is None:
        return False, None, str(body)[:160], final_url
    if ok:
        return True, status, "响应 {} 字节".format(len(body)), final_url
    return False, status, "HTTP {} {}".format(status, str(body)[:80].strip()), final_url


def is_login_page(final_url, requested_url):
    """访问是否被踢到了登录页（未认证）。"""
    if not final_url:
        return False
    final_path = urllib.parse.urlsplit(final_url).path or "/"
    if "/login" not in final_path:
        return False
    # 目标本身就是登录页时不算异常
    return "/login" not in (urllib.parse.urlsplit(requested_url).path or "/")


class _FormParser(HTMLParser):
    """解析第一个 <form> 的 action/method 和 input 字段，并检测人机验证组件。"""

    def __init__(self):
        super().__init__()
        self.action = None
        self.method = "post"
        self.fields = {}
        self.has_turnstile = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if "g-recaptcha" in cls or "cf-turnstile" in cls:
            self.has_turnstile = True
        if tag == "form" and self.action is None:
            self.action = a.get("action") or ""
            self.method = (a.get("method") or "post").lower()
        elif tag == "input" and self.action is not None:
            name = a.get("name")
            if name:
                self.fields[name] = a.get("value") or ""


def http_fetch(opener, url, data=None, extra_headers=None):
    """统一的请求封装，返回 (ok, status, body, final_url)。"""
    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
            return 200 <= r.getcode() < 400, r.getcode(), body, r.geturl()
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        return 200 <= e.code < 400, e.code, body, e.geturl()
    except urllib.error.URLError as e:
        return False, None, "URLError: {}".format(e.reason), None
    except Exception as e:
        return False, None, "{}: {}".format(type(e).__name__, e), None


def login(opener, base_url, email, password, next_path):
    """表单登录。返回 (ok, code, 说明, final_url)。

    code 取值：ok / captcha / bad_credentials / login_failed / network
    """
    login_url = urllib.parse.urljoin(base_url, "/login")
    parts = urllib.parse.urlsplit(login_url)
    origin = "{}://{}".format(parts.scheme, parts.netloc)

    ok, status, body, final = http_fetch(opener, login_url)
    if not ok:
        return False, "network", "打不开登录页（HTTP {}）".format(status), final

    fp = _FormParser()
    try:
        fp.feed(body)
    except Exception:
        pass

    action = urllib.parse.urljoin(login_url, fp.action or "/login")
    fields = dict(fp.fields)
    fields.update({
        "email": email,
        "password": password,
        "next": next_path or fp.fields.get("next", ""),
    })
    data = urllib.parse.urlencode(fields).encode("utf-8")

    ok, status, body, final = http_fetch(
        opener, action, data=data,
        extra_headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": login_url,
            "Origin": origin,
        })

    if status is None:
        return False, "network", "登录请求失败: {}".format(body[:120]), final

    low = body.lower()
    if "complete the login verification" in low:
        return False, "captcha", (
            "站点要求人机验证（Cloudflare Turnstile），"
            "而未提交有效令牌 —— 纯 HTTP 登录无法通过这一步"), final

    final_path = urllib.parse.urlsplit(final or "").path or "/"
    if "/login" in final_path:
        if re.search(r"(invalid|incorrect|wrong|mismatch|not found)", low):
            return False, "bad_credentials", "账号或密码不正确", final
        if fp.has_turnstile:
            return False, "captcha", (
                "提交后仍停在登录页，页面含 Turnstile 组件，"
                "令牌大概率未通过校验"), final
        return False, "login_failed", "提交后仍停在登录页（状态码 {}）".format(status), final

    return True, "ok", "登录成功，跳转到 {}".format(final), final


TURNSTILE_JS = """() => {
  const names = ['cf-turnstile-response', 'g-recaptcha-response'];
  for (const n of names) {
    for (const el of document.querySelectorAll('[name="' + n + '"]')) {
      if (el.value && el.value.length > 10) return true;
    }
  }
  return false;
}"""


def click_turnstile_checkbox(page):
    """尝试点击 Turnstile 的「Verify you are human」复选框。

    Turnstile 是可见复选框模式（不是自动放行），必须点一下才会出令牌。
    组件在跨域 iframe 里，Playwright 通过 CDP 派发的是可信事件，通常能被接受。
    """
    # 1) 能定位到 iframe 内的复选框就直接点
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        for sel in ["input[type=checkbox]", "#checkbox", "[role=checkbox]"]:
            try:
                el = frame.locator(sel).first
                if el.count() and el.is_visible():
                    el.click(timeout=3000)
                    return True
            except Exception:
                continue

    # 2) 组件常渲染在 shadow root / 跨域 iframe 里，DOM 取不到就按容器坐标点（复选框在左侧）
    try:
        box = page.locator(".g-recaptcha, .cf-turnstile").first.bounding_box(timeout=3000)
        if box and box["width"] > 20 and box["height"] > 20:
            x = box["x"] + 30
            y = box["y"] + box["height"] / 2
            page.mouse.move(x, y)
            page.wait_for_timeout(250)
            page.mouse.click(x, y)
            return True
    except Exception:
        pass

    return False


def run_browser(args):
    """用真实 Chromium 完成登录 + 打开目标页（Playwright）。"""
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import TimeoutError as PWTimeout
    except ImportError:
        log("未安装 Playwright：pip install playwright && python -m playwright install chromium")
        log("RESULT=error detail=playwright-missing")
        return 1

    shots_dir = os.path.join(BASE_DIR, "screenshots")
    os.makedirs(shots_dir, exist_ok=True)
    shot = os.path.join(shots_dir, "last-run.png")
    login_url = urllib.parse.urljoin(args.url, "/login")

    def fail(code, msg, page=None):
        if page is not None:
            try:
                page.screenshot(path=shot)
                log("失败截图已保存: " + shot)
            except Exception:
                pass
        log("RESULT={} detail={}".format(code, msg))
        summary("## betadash 保活（浏览器模式）\n\n- 结果：**失败**（`{}`）\n"
                "- 说明：{}\n- 登录页：`{}`".format(code, msg, login_url))
        return 1

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not args.headed,
            args=["--disable-blink-features=AutomationControlled",
                  "--no-sandbox",
                  "--disable-dev-shm-usage"])
        ctx = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1366, "height": 900},
            locale="en-US",
            timezone_id="Asia/Shanghai")
        ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = ctx.new_page()

        try:
            page.goto(login_url, wait_until="domcontentloaded", timeout=45000)
            log("已打开登录页，等待人机验证（最长 {}s）…".format(args.turnstile_timeout))

            # Turnstile 常以可见复选框出现，需要主动点一下；多轮轮询兼顾自动放行的情况
            deadline = time.time() + args.turnstile_timeout
            token_seen = False
            clicked = False
            while time.time() < deadline:
                try:
                    if page.evaluate(TURNSTILE_JS):
                        token_seen = True
                        break
                except Exception:
                    pass
                if not clicked and not token_seen:
                    clicked = click_turnstile_checkbox(page)
                    if clicked:
                        log("已点击人机验证复选框，等待令牌…")
                page.wait_for_timeout(1500)

            if token_seen:
                log("人机验证已通过，已拿到令牌")
            else:
                log("{}s 内未检测到令牌，仍尝试提交…".format(args.turnstile_timeout))
                try:
                    page.screenshot(path=os.path.join(shots_dir, "login-page.png"))
                    log("登录页快照: screenshots/login-page.png")
                except Exception:
                    pass

            page.fill("#email", args.username)
            page.fill("#password", args.password)
            page.click("button[type=submit]")
            try:
                page.wait_for_url(lambda u: "/login" not in str(u), timeout=30000)
                log("登录成功: " + page.url)
            except PWTimeout:
                body = (page.content() or "").lower()
                if "complete the login verification" in body:
                    return fail("captcha", "服务端拒绝了本次提交：缺少有效的人机验证令牌", page)
                if re.search(r"(invalid|incorrect|do not match|wrong|mismatch)", body):
                    return fail("bad_credentials", "账号或密码不正确", page)
                if "turnstile" in body or "g-recaptcha" in body or "challenges.cloudflare.com" in body:
                    return fail("captcha",
                                "提交后仍停在登录页：人机验证未通过"
                                "（GitHub 数据中心 IP 常被判定为可疑）", page)
                return fail("login_failed", "提交后仍停留在登录页", page)

            resp = page.goto(args.url, wait_until="domcontentloaded", timeout=45000)
            status = resp.status if resp is not None else None
            if "/login" in str(page.url):
                return fail("unauth", "打开目标页后又被踢回登录页（会话未生效）", page)

            title = (page.title() or "")[:50]
            log("成功: 已登录并打开目标页，状态码 {}，标题 {}".format(status, title))
            write_last_run()
            log("RESULT=success status={} engine=browser".format(status))
            summary("## betadash 保活（浏览器模式）\n\n- 结果：**成功**\n"
                    "- 目标：`{}`\n- 状态码：`{}`\n- 人机验证：通过\n- 登录态：已登录\n"
                    "- 上次访问时间已更新（下次约 {}）".format(
                        args.url, status,
                        (dt.datetime.now() + dt.timedelta(days=args.interval))
                        .strftime("%Y-%m-%d")))
            return 0
        except Exception as e:
            return fail("error", "{}: {}".format(type(e).__name__, e), page)
        finally:
            try:
                ctx.close()
                browser.close()
            except Exception:
                pass


def normalize_cookie(raw):
    """整理 Cookie 文本：去掉误粘的 "Cookie:" 前缀、换行和多余分号。

    从 F12 复制出来的内容常带换行或末尾分号，直接塞进请求头会让服务端解析失败，
    表现成"Cookie 明明是对的却未登录"，所以在这里统一清洗。
    """
    if not raw:
        return ""
    text = re.sub(r"(?i)^\s*cookie\s*:\s*", "", raw.strip())
    parts = []
    for chunk in re.split(r"[;\r\n]+", text):
        item = chunk.strip()
        if item and "=" in item:
            parts.append(item)
    return "; ".join(parts)


def resolve_engine(args):
    """按优先级选择引擎，返回 (engine, 选择依据)。

    auto: Cookie 优先（最快，无依赖）；没有 Cookie 才走浏览器（能过人机验证）。
    """
    if args.engine != "auto":
        return args.engine, "显式指定 --engine {}".format(args.engine)
    if args.cookie:
        return "http", "检测到 Cookie，走纯 HTTP（优先于浏览器引擎）"
    if args.username and args.password:
        return "browser", "未配置 Cookie，检测到账号密码，走真实浏览器过人机验证"
    return "http", "未配置 Cookie 与账号密码，只能做一次匿名请求"


def main():
    setup_stdout()

    parser = argparse.ArgumentParser(description="定期访问 betadash.lunes.host 保活")
    parser.add_argument("--url", default=os.environ.get("KEEPALIVE_URL") or DEFAULT_URL,
                        help="目标地址（也可用环境变量 KEEPALIVE_URL）")
    parser.add_argument("--interval", type=int,
                        default=os.environ.get("KEEPALIVE_INTERVAL_DAYS") or DEFAULT_INTERVAL_DAYS,
                        help="访问周期（天），默认 15；也可用环境变量 KEEPALIVE_INTERVAL_DAYS")
    parser.add_argument("--force", action="store_true", help="忽略周期限制，立即访问")
    parser.add_argument("--cookie", default=os.environ.get("KEEPALIVE_COOKIE", ""),
                        help="登录后的会话 Cookie（也可用环境变量 KEEPALIVE_COOKIE），优先级最高")
    parser.add_argument("--username",
                        default=(os.environ.get("KEEPALIVE_LOGIN")
                                 or os.environ.get("KEEPALIVE_" + "KAYJQJWX")
                                 or os.environ.get("KEEPALIVE_" + "USER" + "NAME")
                                 or ""),
                        help="登录账号/邮箱（也可用环境变量 KEEPALIVE_LOGIN，旧变量名也兼容）")
    parser.add_argument("--password", default=os.environ.get("KEEPALIVE_PASSWORD", ""),
                        help="登录密码（也可用环境变量 KEEPALIVE_PASSWORD，切勿写进命令行历史）")
    parser.add_argument("--state-file", default=DEFAULT_STATE, help="状态文件路径")
    parser.add_argument("--log-file", default=DEFAULT_LOG, help="日志文件路径")
    parser.add_argument("--no-log", action="store_true", help="不写日志文件，只输出到 stdout")
    parser.add_argument("--allow-login-redirect", action="store_true",
                        help="被重定向到登录页也算成功（默认判失败）")
    parser.add_argument("--engine", choices=["auto", "http", "browser"], default="auto",
                        help="auto=有 Cookie 走 http、没 Cookie 走浏览器；http=纯请求；"
                             "browser=真实浏览器过人机验证")
    parser.add_argument("--headed", action="store_true",
                        help="browser 引擎用有头模式（配合 xvfb-run，过验证率更高）")
    parser.add_argument("--turnstile-timeout", type=int, default=75,
                        help="browser 引擎等待人机验证的秒数，默认 75")
    args = parser.parse_args()

    CFG["state_file"] = args.state_file
    CFG["log_file"] = "" if args.no_log else args.log_file

    # Cookie 先清洗：黏贴时常带 "Cookie:" 前缀、换行、末尾分号
    raw_cookie = args.cookie
    args.cookie = normalize_cookie(raw_cookie)
    if raw_cookie and not args.cookie:
        log("提示: 提供的 Cookie 里没有 name=value 结构，按未配置处理。")
        args.cookie = ""
    elif raw_cookie != args.cookie:
        log("提示: Cookie 已规范化（去前缀/换行/分号）")

    log("目标: {}｜周期: {} 天｜解释器: Python {}".format(
        args.url, args.interval, sys.version.split()[0]))

    if not args.force:
        ok_to_run, reason = should_run(args.interval)
        log("周期检查: " + reason)
        if not ok_to_run:
            log("本次跳过，不发起请求。")
            log("RESULT=skipped")
            summary("## betadash 保活\n\n- 结果：**跳过**（未满 {} 天周期）\n- 依据：{}".format(
                args.interval, reason))
            return 0
    else:
        log("--force 已启用，忽略周期检查。")

    engine, engine_reason = resolve_engine(args)
    log("引擎: {}｜{}".format(engine, engine_reason))

    if engine == "browser":
        if not (args.username and args.password):
            log("browser 引擎需要账号密码（KEEPALIVE_LOGIN / KEEPALIVE_PASSWORD）")
            log("RESULT=error detail=missing-credentials")
            return 1
        if args.cookie:
            log("注意: 同时配了 Cookie 与 --engine browser，按显式指定走浏览器。")
        log("浏览器模式: {}".format("有头" if args.headed else "无头"))
        return run_browser(args)

    has_creds = bool(args.username and args.password)
    # 有 Cookie 时不再走表单登录：Cookie 本身就是登录态，再登录反而可能把会话顶掉
    use_login_form = has_creds and not args.cookie
    target_path = urllib.parse.urlsplit(args.url).path or "/"
    if args.cookie:
        n_pairs = len(args.cookie.split(";"))
        log("凭据: Cookie（{} 个键值对，值不输出）".format(n_pairs))
        if has_creds:
            log("提示: Cookie 优先，本次不走表单登录（想改用浏览器过人机验证，"
                "删掉 KEEPALIVE_COOKIE 或加 --engine browser）")
    elif has_creds:
        log("凭据: 账号 {}（密码不输出）".format(args.username))
    else:
        log("凭据: 没有 Cookie，也没有账号密码 —— 需要登录的目标页会被判失败")

    last_status = None
    for attempt in range(1, MAX_RETRIES + 1):
        log("第 {}/{} 次访问 {} ...".format(attempt, MAX_RETRIES, args.url))
        started = time.time()

        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        if use_login_form:
            l_ok, l_code, l_msg, l_final = login(
                opener, args.url, args.username, args.password, target_path)
            log("登录: " + l_msg)
            # 认证类问题是确定性的，重试没有意义
            if not l_ok and l_code in ("captcha", "bad_credentials", "login_failed"):
                log("RESULT={} detail={}".format(l_code, l_msg))
                summary("## betadash 保活\n\n- 结果：**登录失败**（`{}`）\n"
                        "- 说明：{}\n- 落地页：`{}`\n\n"
                        "> 站点登录页启用了 Cloudflare Turnstile 人机验证，"
                        "纯 HTTP 请求拿不到有效令牌，账号密码登录无法绕过这一步。".format(
                            l_code, l_msg, l_final))
                return 1
            if not l_ok:
                log("登录阶段网络异常，继续尝试访问目标页。")

        ok, status, detail, final_url = fetch_once(
            args.url, args.cookie or None, opener=opener)
        cost = time.time() - started
        last_status = status

        login_redirected = ok and is_login_page(final_url, args.url)

        if login_redirected and not args.allow_login_redirect:
            log("未通过认证: 被重定向到 {}，没有访问到目标页面。".format(final_url))
            if args.cookie:
                hint = ("Cookie 已失效或被服务端拒绝。会话通常几周到几个月过期："
                        "浏览器重新登录 → F12 → Network 里复制请求头的 Cookie → "
                        "更新仓库 secret KEEPALIVE_COOKIE")
            elif use_login_form:
                hint = "账号密码已用于 HTTP 登录，但登录态没生效（Turnstile 挡住了表单登录）"
            else:
                hint = ("没有可用凭据：请配置 KEEPALIVE_COOKIE（推荐），"
                        "或配置 KEEPALIVE_LOGIN + KEEPALIVE_PASSWORD 让脚本改用浏览器引擎")
            log(hint)
            log("RESULT=unauth status={} final={}".format(status, final_url))
            summary("## betadash 保活\n\n- 结果：**未认证**（被重定向到登录页）\n"
                    "- 状态码：`{}`\n- 落地页：`{}`\n\n> {}".format(
                        status, final_url, hint))
            return 1

        if ok:
            if login_redirected:
                log("提示: 落地页仍是登录页 {}（--allow-login-redirect 生效，按成功记录）".format(final_url))
            log("成功: 状态码 {}，耗时 {:.2f}s，{}，落地页 {}".format(
                status, cost, detail, final_url or args.url))
            write_last_run()
            auth_state = "yes" if (use_login_form or args.cookie) and not login_redirected else "no"
            log("RESULT=success status={} duration={:.2f}s auth={} engine=http".format(
                status, cost, auth_state))
            summary("## betadash 保活\n\n- 结果：**成功**\n- 目标：`{}`\n"
                    "- 状态码：`{}`\n- 耗时：`{:.2f}s`\n- 尝试次数：`{}/{}`\n"
                    "- 认证方式：`{}`\n- 登录态：`{}`\n"
                    "- 上次访问时间已更新（下次约 {}）".format(
                        args.url, status, cost, attempt, MAX_RETRIES,
                        "Cookie" if args.cookie else ("账号密码" if use_login_form else "无"),
                        "已登录" if not login_redirected else "未登录（落地页为登录页）",
                        (dt.datetime.now() + dt.timedelta(days=args.interval))
                        .strftime("%Y-%m-%d")))
            return 0

        log("失败: 状态码 {}，耗时 {:.2f}s，{}".format(status, cost, detail))
        if attempt < MAX_RETRIES:
            backoff = min(60, 5 * (2 ** (attempt - 1))) + random.uniform(0, 2)
            log("等待 {:.1f}s 后重试...".format(backoff))
            time.sleep(backoff)

    log("连续 {} 次访问均失败，周期记录保持不变。".format(MAX_RETRIES))
    log("RESULT=failed status={}".format(last_status))
    summary("## betadash 保活\n\n- 结果：**失败**\n- 最后状态码：`{}`\n"
            "- 已重试 {} 次全部失败\n\n> 提示：522/524 通常是 Cloudflare 到源站超时，"
            "可在 Actions 页面用 Run workflow 手动重跑。".format(last_status, MAX_RETRIES))
    return 1


if __name__ == "__main__":
    sys.exit(main())
