"""灵动输入法 更新检查（v2.3.75 起）。

方案 A+B：
- 菜单「检查更新…」手动检查（点击后弹窗给出结果）；
- 启动 15 秒后静默检查一次，之后每 24 小时一次，有新版本在菜单标题标出。

唯一的联网行为：GET GitHub 公开 Releases API（不带任何本机数据）。
任何网络 / 解析失败都返回 None / status='error'，绝不抛异常、绝不弹错框打扰。
"""

import json
import re
import urllib.request

RELEASES_API = "https://api.github.com/repos/lei3456117-svg/lingdong-ime/releases/latest"
RELEASES_PAGE = "https://github.com/lei3456117-svg/lingdong-ime/releases"
USER_AGENT = "LingdongIME-Updater"
TIMEOUT_SECONDS = 4.0


def parse_version(tag):
    """'v2.3.75' / '2.3.75' → (2, 3, 75)；解析失败返回 None。"""
    if not isinstance(tag, str):
        return None
    m = re.match(r"^v?(\d+(?:\.\d+)*)(?:[-+][0-9A-Za-z.\-]+)?$", tag.strip())
    if not m:
        return None
    try:
        return tuple(int(p) for p in m.group(1).split("."))
    except ValueError:
        return None


def is_newer(latest_tag, current_version):
    """最新版本是否比当前版本新；任意一方解析失败一律当「不提示」。"""
    latest = parse_version(latest_tag)
    current = parse_version(current_version)
    if latest is None or current is None:
        return False
    width = max(len(latest), len(current))
    return (latest + (0,) * (width - len(latest))) > (current + (0,) * (width - len(current)))


def fetch_latest_release(timeout=TIMEOUT_SECONDS, opener=None):
    """读取最新的公开 Release；任何网络/解析失败返回 None。

    Returns dict(tag, html_url, published_at, assets=[{name, size, url}]) or None.
    """
    opener = opener or urllib.request.urlopen
    req = urllib.request.Request(
        RELEASES_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
    )
    try:
        with opener(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.strip():
        return None
    assets = []
    for a in data.get("assets") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str):
            assets.append({
                "name": a.get("name", ""),
                "size": a.get("size", 0),
                "url": a.get("browser_download_url", ""),
            })
    html_url = data.get("html_url")
    return {
        "tag": tag.strip(),
        "html_url": html_url if isinstance(html_url, str) and html_url else RELEASES_PAGE,
        "published_at": data.get("published_at") or "",
        "assets": assets,
    }


def check_for_update(current_version, timeout=TIMEOUT_SECONDS, opener=None):
    """返回 dict(status='update'|'latest'|'error', current_version, latest)。"""
    release = fetch_latest_release(timeout=timeout, opener=opener)
    if release is None:
        return {"status": "error", "current_version": current_version, "latest": None}
    if is_newer(release["tag"], current_version):
        return {"status": "update", "current_version": current_version, "latest": release}
    return {"status": "latest", "current_version": current_version, "latest": release}
