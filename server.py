import asyncio
import base64
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import Lock
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parent
BASE = "https://ai.zhuangxiuyunying.xyz"
SESSION = ROOT / ".taiji-session.json"
LOGS = ROOT / "logs"
EDITOR = "写下你的图像描述"
LOCK = Lock()
mcp = FastMCP("taiji-image", instructions=(
    "先用 image_options 读取模型、尺寸、预计积分和当日余额。"
    "缺少模型或尺寸时询问用户。展示所选模型、尺寸、预计积分和余额，"
    "只有用户确认后才调用 generate_image。报价变化时重新询问。"
))


class ImageTask:
    def __init__(self):
        self.id = uuid4().hex
        self.path = LOGS / f"{self.id}.jsonl"
        self.started = time.monotonic()
        self.stage = "校验参数"
        self.detail = "检查提示词和模型"
        LOGS.mkdir(exist_ok=True)
        self.record(self.stage, self.detail)

    def record(self, stage, detail, *, status="running", **fields):
        self.stage = stage
        self.detail = detail
        event = {
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "task_id": self.id,
            "stage": stage,
            "status": status,
            "elapsed_seconds": round(time.monotonic() - self.started, 1),
            "detail": detail,
            **fields,
        }
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(event, ensure_ascii=False) + "\n")


class ImageTaskError(RuntimeError):
    pass


@contextmanager
def browser_page(interactive=False):
    with LOCK, sync_playwright() as playwright:
        channel = os.getenv("TAIJI_BROWSER_CHANNEL") or None
        executable = os.getenv("TAIJI_BROWSER_EXECUTABLE") or None
        browser = playwright.chromium.launch(
            executable_path=executable,
            channel=None if executable else channel,
            headless=not interactive,
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 1000},
            storage_state=str(SESSION) if SESSION.exists() else None
        )
        try:
            yield context.new_page()
        finally:
            browser.close()


def save_session(page):
    temporary = SESSION.with_suffix(".tmp")
    page.context.storage_state(path=str(temporary), indexed_db=True)
    temporary.chmod(0o600)
    temporary.replace(SESSION)


def open_workspace(page, interactive=False):
    page.goto(f"{BASE}/draw", wait_until="domcontentloaded", timeout=30000)
    editor = page.get_by_role("textbox", name=EDITOR)
    login = page.get_by_placeholder("请输入邮箱/手机号码", exact=True)
    login_required = page.get_by_text("请您先进行登录，享受完整的创作体验", exact=True)
    editor.or_(login).or_(login_required).first.wait_for(timeout=20000)
    if editor.is_visible():
        return "已复用本机会话"
    if not login.is_visible():
        page.goto(f"{BASE}/auth", wait_until="domcontentloaded", timeout=30000)
        login.wait_for(timeout=20000)

    if interactive:
        print("请在打开的浏览器完成登录，然后进入绘画页。", file=sys.stderr)
    else:
        account = os.getenv("TAIJI_ACCOUNT")
        password = os.getenv("TAIJI_PASSWORD")
        if not account or not password or os.getenv("TAIJI_ACCEPT_TERMS") != "1":
            raise ImageTaskError("请运行 python server.py login，或配置账号密码和协议确认。")
        if not page.url.startswith(f"{BASE}/auth"):
            raise ImageTaskError("登录地址与预期不一致。")
        login.fill(account)
        page.get_by_placeholder("请输入密码", exact=True).fill(password)
        agreement = page.get_by_role("checkbox", name=re.compile("我已经阅读并同意"))
        if not agreement.is_checked():
            agreement.press("Space")
            expect(agreement).to_be_checked()
        page.get_by_role("button", name="立即登录", exact=True).click()

    drawing = page.get_by_role("link", name="绘画", exact=True)
    editor.or_(drawing).first.wait_for(timeout=180000 if interactive else 25000)
    if not editor.is_visible():
        notice = page.get_by_role("button", name="我已知晓", exact=True)
        if notice.is_visible():
            notice.click()
        drawing.click()
        editor.wait_for(timeout=20000)
    save_session(page)
    return "已登录并保存本机会话"


def open_drawing_tools(page):
    notice = page.get_by_role("button", name="我已知晓", exact=True)
    if notice.is_visible():
        notice.click()
    controls = page.locator("button.ai-float-tool-btn")
    expect(controls.nth(2)).to_be_visible()
    expect(controls.first).to_have_text("全能生图")
    return controls


def read_daily_credits(page):
    click_drawing_control(page, page.get_by_role("button", name="我的套餐", exact=True))
    daily = page.get_by_text("每日刷新", exact=True)
    daily.first.wait_for()
    if daily.count() != 1:
        raise ImageTaskError("无法唯一识别每日刷新额度。")
    card = daily.evaluate("(e) => e.parentElement.parentElement.parentElement.parentElement.innerText")
    match = re.search(r"(?:^|\n)([\d,]+)\s*\n/\s*([\d,]+)\s*积分", card)
    if not match or "有效" not in card.splitlines():
        raise ImageTaskError("无法核实有效的每日刷新积分。")
    remaining, daily_limit = (int(value.replace(",", "")) for value in match.groups())
    return {"remaining_credits": remaining, "daily_credit_limit": daily_limit}


def displayed_credits(text):
    match = re.search(r"([\d,]+)\s*积分", text)
    if not match:
        raise ImageTaskError("网站未显示可识别的积分价格。")
    return int(match[1].replace(",", ""))


def choose_model(page, controls, group, model):
    click_drawing_control(page, controls.nth(1))
    page.locator(".ai-float-model-label").and_(page.get_by_text(group, exact=True)).click()
    page.locator(".ai-float-version-label").and_(page.get_by_text(model, exact=True)).click()
    expect(controls.nth(1)).to_have_text(f"{group} {model}")


def click_drawing_control(page, control):
    try:
        control.click(timeout=6000)
    except PlaywrightTimeout:
        notice = page.get_by_role("button", name="我已知晓", exact=True)
        if notice.is_visible():
            notice.click()
        control.press("Enter", timeout=6000)


def configure_image(page, controls, size):
    controls.nth(2).click()
    panel = page.get_by_text(re.compile(r"^尺寸\s*\*?$")).last
    selector = panel.locator("xpath=../..").locator(".n-base-selection")
    selector.click()
    options = page.locator(".n-base-select-option:visible")
    options.first.wait_for()
    sizes = []
    for text in options.all_inner_texts():
        lines = text.splitlines()
        if lines and lines[0] != "自定义":
            sizes.append({"size": lines[0], "label": " ".join(lines)})
    if size is not None:
        if not any(entry["size"] == size for entry in sizes):
            raise ImageTaskError(f"此服务未接入所选模型的尺寸 {size}。请重新查询可选尺寸。")
        option = options.filter(has=page.get_by_text(size, exact=True))
        if option.count() != 1:
            raise ImageTaskError(f"无法唯一识别尺寸 {size}。请重新查询可选尺寸。")
        option.click()
        expect(selector).to_contain_text(size)
    else:
        page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    price = displayed_credits(page.locator(".ai-float-credits").inner_text())
    return {"sizes": sizes, "settings": controls.nth(2).inner_text().splitlines(), "estimated_credits": price}


def inspect_options(group=None, model=None, size=None):
    if (group is None) != (model is None) or (size is not None and model is None):
        raise ImageTaskError("请同时填写模型分类和模型名称，再指定尺寸。")
    with browser_page() as page:
        open_workspace(page)
        controls = open_drawing_tools(page)
        if model is not None:
            choose_model(page, controls, group, model)
            quote = configure_image(page, controls, size)
            daily = read_daily_credits(page)
            return {"group": group, "model": model, "size": size, **quote, **daily,
                    "affordable": daily["remaining_credits"] >= quote["estimated_credits"]}
        click_drawing_control(page, controls.nth(1))
        labels = page.locator(".ai-float-model-label")
        labels.first.wait_for()
        catalog = []
        for category in labels.all_inner_texts():
            labels.and_(page.get_by_text(category, exact=True)).click()
            versions = page.locator(".ai-float-version-item")
            versions.first.wait_for()
            for version in versions.all():
                catalog.append({
                    "group": category,
                    "model": version.locator(".ai-float-version-label").inner_text(),
                    "listed_credits": displayed_credits(version.locator(".ai-float-version-integral").inner_text()),
                })
        page.keyboard.press("Escape")
        return {"models": catalog, **read_daily_credits(page)}


def generate_image(prompt: str, model: str, group: str, size: str, confirmed_credits: int,
                   reference_images: list[str] | None = None) -> dict:
    """Generate one private text-to-image result using the site's existing daily credits."""
    task = ImageTask()
    try:
        result = run_generation(task, prompt, model, group, size, confirmed_credits, reference_images)
    except Exception as exc:
        if isinstance(exc, ImageTaskError):
            reason = str(exc)
        else:
            reason = "操作超时" if isinstance(exc, PlaywrightTimeout) else "操作出现异常"
            reason = f"{reason}（{type(exc).__name__}）。{task.detail}。"
        task.record(task.stage, reason, status="failed", error_type=type(exc).__name__)
        raise ImageTaskError(f"任务 {task.id}｜{task.stage}｜{reason} 日志：{task.path}") from None
    task.record("完成", "图片已保存", status="completed", file=result["file"],
                width=result["width"], height=result["height"],
                requested_ratio_matches=result["requested_ratio_matches"])
    return {**result, "task_id": task.id, "log_file": str(task.path)}


def reference_paths(reference_images):
    files = []
    for index, entry in enumerate(reference_images or [], start=1):
        path = Path(entry)
        try:
            if not path.is_absolute() or not path.is_file():
                raise OSError
            with path.open("rb") as source:
                header = source.read(12)
        except OSError:
            header = b""
        suffix = path.suffix.lower()
        valid = (
            (suffix == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
            or (suffix in {".jpg", ".jpeg"} and header.startswith(b"\xff\xd8\xff"))
            or (suffix == ".webp" and header[:4] == b"RIFF" and header[8:12] == b"WEBP")
        )
        if not valid:
            raise ImageTaskError(f"第 {index} 张参考图必须是可读取的非空 PNG、JPEG 或 WebP 本地绝对路径。")
        resolved = path.resolve()
        if resolved in files:
            raise ImageTaskError(f"第 {index} 张参考图与前面的文件重复。")
        files.append(resolved)
    return files


def attach_references(page, files, task):
    uploaders = page.locator(".ai-float-ref-upload")
    if uploaders.count() != 1:
        raise ImageTaskError("此模型的普通参考图上传控件无法唯一识别。")
    uploader = uploaders.first
    ready = uploader.locator(".n-upload-file-info__thumbnail img")
    task.record("上传参考图", f"准备添加 {len(files)} 张参考图")
    for index, file in enumerate(files, start=1):
        task.record("上传参考图", f"添加第 {index} 张，共 {len(files)} 张")
        if not uploader.locator(".n-upload-trigger").is_visible():
            raise ImageTaskError(f"当前模型无法继续添加参考图，网页已接收 {index - 1} 张。")
        uploader.locator("input[type=file]").set_input_files(file)
        ready.nth(index - 1).wait_for(state="visible", timeout=20000)
    task.record("上传参考图", f"网页已显示全部 {len(files)} 张参考图的预览")


def run_generation(task, prompt, model, group, size, confirmed_credits, reference_images):
    prompt = prompt.strip()
    if not prompt:
        raise ImageTaskError("请输入提示词。")
    if not all(value.strip() for value in (model, group, size)) or confirmed_credits < 0:
        raise ImageTaskError("需要用户确认模型分类、模型、尺寸和预计积分。")
    files = reference_paths(reference_images)

    task.record("启动浏览器", "等待可用浏览器并启动")
    with browser_page() as page:
        task.record("检查登录", "访问绘画页并检查会话")
        login_detail = open_workspace(page)
        task.record("检查登录", login_detail)
        task.record("核对额度", "读取每日刷新套餐的实时余额")
        balance = read_daily_credits(page)["remaining_credits"]
        if balance < confirmed_credits:
            raise ImageTaskError(f"当日剩余 {balance} 积分，预计需要 {confirmed_credits} 积分。")
        open_workspace(page)
        task.record("准备生图", "选择所确认的模型和尺寸，核对实时价格", model=model, group=group, size=size)
        controls = open_drawing_tools(page)
        choose_model(page, controls, group, model)
        configure_image(page, controls, size)
        if page.get_by_role("button", name="生成中", exact=True).is_visible():
            raise ImageTaskError("绘画页面已有正在生成的任务，请等它完成后再提交。")
        if drawing_task(page, prompt).count():
            raise ImageTaskError("当前页面已显示相同提示词，请先查看现有任务，或修改提示词后再提交。")
        if files:
            attach_references(page, files, task)
        task.record("核对价格", "对照网页实时价格与用户确认的报价")
        price = displayed_credits(page.locator(".ai-float-credits").inner_text())
        if price != confirmed_credits:
            raise ImageTaskError(f"网页目前显示 {price} 积分，与已确认的 {confirmed_credits} 积分不同。请重新报价。")
        editor = page.get_by_role("textbox", name=EDITOR)
        editor.fill(prompt)
        if size not in controls.nth(2).inner_text().splitlines():
            raise ImageTaskError("网页显示的尺寸与已确认选项不同。请重新报价。")
        task.record("提交任务", "尝试提交。若结果未知，请先检查绘画历史")
        page.locator("button.ai-float-send-btn").click(timeout=10000)

        result = wait_for_image(page, prompt, model, task)
        match = re.fullmatch(r"(\d+):(\d+)", size)
        ratio_matches = None
        if match:
            expected = int(match[1]) / int(match[2])
            actual = result["width"] / result["height"]
            ratio_matches = abs(actual / expected - 1) < 0.02
        return {**result, "group": group, "size": size, "estimated_credits": price,
                "reference_count": len(files), "requested_ratio_matches": ratio_matches}


def drawing_task(page, prompt):
    # MJ and NJ append rendering flags to the visible prompt.
    submitted_text = re.compile(rf"^{re.escape(' '.join(prompt.split()))}(?:\s+--[^\n]+)?$")
    return page.locator(".draw-task-item").filter(
        has=page.get_by_text(submitted_text).and_(page.locator(".task-prompt-text"))
    )


def site_failure(task):
    details = " ".join(task.locator(".n-text").all_inner_texts())
    if re.search(r"额度不足|积分不足|余额不足", details):
        if "上游" in details:
            retry = re.search(r"(?:今天|明天)\s*\d{1,2}:\d{2}\s*后", details)
            when = f"网页提示可于{retry[0]}再试。" if retry else ""
            return f"上游模型额度不足，网站拒绝生成。{when}可选择其他模型。"
        return "网站提示积分或额度不足。请重新查询余额和报价。"
    if "上游异常" in details:
        return "网站报告上游模型异常。请检查绘画历史或选择其他模型。"
    return "站点显示生成失败。可在绘画历史查看该任务。"


def wait_for_image(page, prompt, model, progress):
    task = drawing_task(page, prompt)
    deadline = time.monotonic() + 360
    progress.record("等待出图", "已点击提交，等待任务出现在绘画历史")
    observed = None
    next_report = time.monotonic() + 15
    while time.monotonic() < deadline:
        if task.count() == 1:
            if task.get_by_text("失败", exact=True).count():
                raise ImageTaskError(site_failure(task))
            status = "已在绘画历史找到任务，等待网站出图"
            site_progress = task.get_by_text(re.compile(r"^进度[：:]\s*\d+%$")).first
            if site_progress.count():
                status = f"网站{site_progress.inner_text().strip()}"
            if task.get_by_text("完成", exact=True).count():
                image = task.locator('.draw-images-scroll-item img[src^="https://s3.taiyangai.cn/"]').first
                if image.count():
                    progress.record("下载图片", "网站已出图，若下载失败可到绘画历史查看")
                    return download_image(page, image.get_attribute("src"), model)
                status = "网站显示完成，等待成图地址"
            if status != observed:
                progress.record("等待出图", status)
                observed = status
                next_report = time.monotonic() + 15
        if time.monotonic() >= next_report:
            progress.record("等待出图", progress.detail)
            next_report = time.monotonic() + 15
        time.sleep(2)
    raise ImageTaskError(f"{progress.detail}，等待结果超时。请先查看网站绘画历史，避免重复扣积分。")


def download_image(page, url, model):
    response = page.request.get(url, timeout=30000)
    content_type = response.headers.get("content-type", "").split(";")[0]
    suffix = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(content_type)
    if not response.ok or not suffix:
        raise ImageTaskError("站点已出图，但文件下载失败，可到绘画历史中查看。")
    body = response.body()
    encoded = base64.b64encode(body).decode("ascii")
    width, height = page.evaluate(
        """async dataUrl => {
            const image = new Image();
            image.src = dataUrl;
            await image.decode();
            return [image.naturalWidth, image.naturalHeight];
        }""",
        f"data:{content_type};base64,{encoded}",
    )
    output = ROOT / "output"
    output.mkdir(exist_ok=True)
    path = output / f"{uuid4().hex}{suffix}"
    path.write_bytes(body)
    return {"status": "completed", "model": model, "file": str(path),
            "width": width, "height": height}


@mcp.tool(name="generate_image")
async def generate_image_tool(prompt: str, model: str, group: str, size: str, confirmed_credits: int,
                              reference_images: list[str] | None = None) -> dict:
    """提交一次生图，可传多张普通参考图的本地绝对路径。先用 image_options 给用户看模型、尺寸、默认设置、预计积分和当天余额。仅在用户明确确认（含参考图）后调用。报告实际宽高，若 requested_ratio_matches 为 false，明确说明实际比例与所选比例不同。"""
    return await asyncio.to_thread(generate_image, prompt, model, group, size, confirmed_credits, reference_images)


@mcp.tool()
async def image_options(group: str | None = None, model: str | None = None, size: str | None = None) -> dict:
    """只读查询，不会生图。无参数列出模型和当天余额；指定分类及模型查询尺寸和默认设置；再指定尺寸返回该组合的预计积分。用户未给定选项时先询问。"""
    return await asyncio.to_thread(inspect_options, group, model, size)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        with browser_page(interactive=True) as page:
            open_workspace(page, interactive=True)
    elif len(sys.argv) in (2, 4, 5) and sys.argv[1] == "options":
        print(json.dumps(inspect_options(*sys.argv[2:]), ensure_ascii=False))
    elif len(sys.argv) >= 7 and sys.argv[1] == "generate":
        prompt, group, model, size, credits, *references = sys.argv[2:]
        print(json.dumps(generate_image(prompt, model, group, size, int(credits), references), ensure_ascii=False))
    elif len(sys.argv) > 1:
        sys.exit('用法：server.py options [分类 模型 [尺寸]] 或 server.py generate "提示词" 分类 模型 尺寸 已确认积分 [参考图路径 ...]')
    else:
        mcp.run(transport="stdio")
