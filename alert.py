#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
开播提醒 · 虎牙 / B站
----------------------------------
检测主播是否开播，一旦开播就推到微信（Server酱 / PushPlus）。

设计成给 GitHub Actions 用的：
  * 每 5 分钟由云端自动跑一次，你电脑关机、软件没开都不影响
  * 用 state.json 记录上一轮状态，只在"从没播 -> 开播"这个瞬间才推送，
    不会每 5 分钟轰炸你一次

常用命令：
  python3 alert.py check        正常检测一轮（Actions 里跑的就是这个）
  python3 alert.py check -n     只看结果不发通知（dry-run）
  python3 alert.py list         列出所有主播当前状态
  python3 alert.py test         发一条测试消息，验证推送配置
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

# ---------------------------------------------------------------- 基础常量

CST = timezone(timedelta(hours=8))            # 北京时间
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("CONFIG_FILE") or BASE_DIR / "config.yaml")
STATE_PATH = Path(os.environ.get("STATE_FILE") or BASE_DIR / "state.json")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}


def log(msg: str) -> None:
    print(f"[{datetime.now(CST):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def die(msg: str, code: int = 1) -> None:
    log(f"✗ {msg}")
    sys.exit(code)


# ---------------------------------------------------------------- 数据结构


@dataclass
class RoomStatus:
    key: str                  # 唯一标识，如 bilibili:6 / huya:660000
    platform: str
    rid: str                  # 平台真实房间号
    name: str                 # 主播名
    live: bool                # 当前是否在直播
    title: str = ""           # 直播间标题
    url: str = ""             # 直播间地址
    live_time: str = ""       # 本次开播时间（平台给的话）
    online: int = 0           # 人气值（平台给的话）
    error: str = ""           # 本轮检测失败原因
    prev_live: bool | None = None   # 上一轮状态：None = 第一次见
    newly_live: bool = False        # 本轮新开播
    went_offline: bool = False      # 本轮刚下播


# ---------------------------------------------------------------- 网络工具


def http_json(url: str, timeout: float = 12, retry: int = 2, headers=None) -> dict:
    """带重试的 GET，返回解析好的 JSON。"""
    last_err: Exception | None = None
    for attempt in range(retry + 1):
        try:
            resp = requests.get(url, headers=headers or HEADERS, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:                      # noqa: BLE001
            last_err = exc
            if attempt < retry:
                time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(str(last_err))


# ---------------------------------------------------------------- 平台：B站


def _bilibili_uname(uid, timeout: float, retry: int) -> str:
    """通过 UID 拿主播昵称，失败就退回 UID 文案。"""
    try:
        data = http_json(
            f"https://api.live.bilibili.com/live_user/v1/Master/info?uid={uid}",
            timeout,
            retry,
        )
        info = (data.get("data") or {}).get("info") or {}
        return (info.get("uname") or "").strip()
    except Exception:                                 # noqa: BLE001
        return ""


def fetch_bilibili(room: dict, timeout: float, retry: int) -> RoomStatus:
    """B站：既支持填直播间号，也支持填 UP 主 UID。"""
    rid = str(room.get("id") or "").strip()
    uid = str(room.get("uid") or "").strip()

    # 只给了 UID：先反查直播间号
    if not rid and uid:
        old = http_json(
            f"https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld?mid={uid}",
            timeout,
            retry,
        )
        rid = str((old.get("data") or {}).get("roomid") or "").strip()
        if not rid or rid == "0":
            raise RuntimeError(f"UID {uid} 还没开通直播间")

    if not rid:
        raise RuntimeError("B站房间缺少 id 或 uid")

    data = http_json(
        f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={rid}",
        timeout,
        retry,
    )
    if data.get("code") != 0:
        raise RuntimeError(
            f"B站接口错误 {data.get('code')}：{data.get('message') or data.get('msg')}"
        )

    d = data.get("data") or {}
    real_rid = str(d.get("room_id") or rid)
    live = d.get("live_status") == 1          # 0=未开播 1=直播中 2=轮播

    name = (room.get("name") or "").strip()
    if not name:
        name = _bilibili_uname(d.get("uid"), timeout, retry) or f"B站 {d.get('uid')}"

    live_time = str(d.get("live_time_ori") or d.get("live_time") or "")
    if live_time.startswith("0000-00-00"):
        live_time = ""

    return RoomStatus(
        key=f"bilibili:{real_rid}",
        platform="bilibili",
        rid=real_rid,
        name=name,
        live=live,
        title=(d.get("title") or "").strip(),
        url=f"https://live.bilibili.com/{real_rid}",
        live_time=live_time,
        online=int(d.get("online") or 0),
    )


# ---------------------------------------------------------------- 平台：虎牙


def fetch_huya(room: dict, timeout: float, retry: int) -> RoomStatus:
    """虎牙：填房间号，即 huya.com/ 后面那串数字。"""
    rid = str(room.get("id") or "").strip()
    if not rid:
        raise RuntimeError("虎牙房间缺少 id")

    data = http_json(
        f"https://mp.huya.com/cache.php?m=Live&do=profileRoom&roomid={rid}",
        timeout,
        retry,
    )
    d = data.get("data") or {}
    profile = d.get("profileInfo") or {}
    status = str(d.get("liveStatus") or "").upper()

    if not profile and not status:
        raise RuntimeError(f"虎牙房间 {rid} 不存在，或接口没返回数据")

    live = status == "ON"
    name = (room.get("name") or profile.get("nick") or f"虎牙 {rid}").strip()

    # 虎牙没有直接的直播间标题，用主播公告当补充信息（截断）
    notice = str(d.get("welcomeText") or "").strip()
    if len(notice) > 60:
        notice = notice[:59] + "…"

    return RoomStatus(
        key=f"huya:{rid}",
        platform="huya",
        rid=rid,
        name=name,
        live=live,
        title=notice,
        url=f"https://www.huya.com/{rid}",
    )


# ---------------------------------------------------------------- 配置与状态

PLATFORM_ALIAS = {
    "bilibili": "bilibili", "b站": "bilibili", "bili": "bilibili",
    "bl": "bilibili", "哔哩哔哩": "bilibili", "bililive": "bilibili",
    "huya": "huya", "虎牙": "huya", "hy": "huya",
}

FETCHER = {"bilibili": fetch_bilibili, "huya": fetch_huya}


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        die(f"找不到配置文件 {CONFIG_PATH}，请把 config.yaml 放在同目录下")

    with open(CONFIG_PATH, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}

    # 环境变量优先（GitHub Secrets 走这条，避免 token 进仓库）
    notify = cfg.get("notify") or {}
    cfg["notify"] = notify

    sc = notify.get("serverchan") or {}
    notify["serverchan"] = sc
    if os.environ.get("SERVERCHAN_SENDKEY"):
        sc["sendkey"] = os.environ["SERVERCHAN_SENDKEY"].strip()

    pp = notify.get("pushplus") or {}
    notify["pushplus"] = pp
    if os.environ.get("PUSHPLUS_TOKEN"):
        pp["token"] = os.environ["PUSHPLUS_TOKEN"].strip()
    if os.environ.get("PUSHPLUS_TOPIC"):
        pp["topic"] = os.environ["PUSHPLUS_TOPIC"].strip()

    return cfg


def normalize_rooms(cfg: dict) -> list[dict]:
    rooms = cfg.get("rooms") or []
    out: list[dict] = []
    for idx, raw in enumerate(rooms, 1):
        if not isinstance(raw, dict):
            log(f"⚠ 第 {idx} 条主播配置格式不对，已跳过")
            continue
        raw_platform = str(raw.get("platform") or "").strip().lower()
        platform = PLATFORM_ALIAS.get(raw_platform)
        if not platform:
            log(f"⚠ 第 {idx} 条主播配置平台无法识别：{raw_platform}，已跳过")
            continue
        if not (raw.get("id") or raw.get("uid")):
            log(f"⚠ 第 {idx} 条主播配置缺少 id 或 uid，已跳过")
            continue
        item = dict(raw)
        item["platform"] = platform
        out.append(item)
    return out


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else {}
    except Exception:                                  # noqa: BLE001
        log("⚠ state.json 解析失败，按首次运行处理")
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
    tmp.replace(STATE_PATH)


# ---------------------------------------------------------------- 通知渠道


def send_serverchan(sendkey: str, title: str, content: str, timeout: float = 15) -> None:
    """
    支持两代 Server酱：
      旧版 SendKey 以 SCT 开头          -> sctapi.ftqq.com
      新版 Server酱³ 以 sctp 开头        -> {uid}.push.ft07.com
    """
    key = sendkey.strip()
    if key.startswith("sctp"):
        matched = re.match(r"sctp(\d+)t", key)
        if not matched:
            raise RuntimeError("Server酱³ 的 SendKey 格式应为 sctp{数字}t...")
        url = f"https://{matched.group(1)}.push.ft07.com/send/{key}.send"
    elif key.startswith("SCT"):
        url = f"https://sctapi.ftqq.com/{key}.send"
    else:
        raise RuntimeError("Server酱 SendKey 应以 SCT 或 sctp 开头")

    resp = requests.post(
        url, data={"title": title, "desp": content}, timeout=timeout
    )
    try:
        result = resp.json()
    except Exception:                                  # noqa: BLE001
        raise RuntimeError(f"Server酱返回非 JSON：{resp.text[:200]}")

    if result.get("code") != 0:
        raise RuntimeError(f"Server酱推送失败：{result}")


def send_pushplus(token: str, title: str, content: str, topic: str = "",
                  timeout: float = 15) -> None:
    payload = {
        "token": token.strip(),
        "title": title,
        "content": content,
        "template": "markdown",
    }
    if topic.strip():
        payload["topic"] = topic.strip()

    resp = requests.post("https://www.pushplus.plus/send", json=payload, timeout=timeout)
    try:
        result = resp.json()
    except Exception:                                  # noqa: BLE001
        raise RuntimeError(f"PushPlus 返回非 JSON：{resp.text[:200]}")

    if result.get("code") != 200:
        raise RuntimeError(f"PushPlus 推送失败：{result}")


def notify_all(cfg: dict, title: str, content: str, dry_run: bool = False) -> bool:
    """向所有已配置渠道推送，任一成功即返回 True。"""
    notify_cfg = cfg.get("notify") or {}
    sc = notify_cfg.get("serverchan") or {}
    pp = notify_cfg.get("pushplus") or {}

    tasks = []
    if (sc.get("sendkey") or "").strip():
        tasks.append(("Server酱", lambda: send_serverchan(sc["sendkey"], title, content)))
    if (pp.get("token") or "").strip():
        tasks.append(("PushPlus",
                      lambda: send_pushplus(pp["token"], title, content, pp.get("topic") or "")))

    if dry_run:
        log(f"[dry-run] 标题：{title}")
        log(f"[dry-run] 正文：\n{content}")
        return True

    if not tasks:
        log("⚠ 没有配置任何推送渠道（serverchan / pushplus），本次不发通知")
        return False

    any_ok = False
    for name, task in tasks:
        try:
            task()
            log(f"✓ {name} 推送成功")
            any_ok = True
        except Exception as exc:                       # noqa: BLE001
            log(f"✗ {name} 推送失败：{exc}")
    return any_ok


# ---------------------------------------------------------------- 消息文案


def _short_time(text: str) -> str:
    """把 "2026-11-14 10:25:51" 压成 "11-14 10:25"，太长的不显示。"""
    text = (text or "").strip()
    if not text or text.startswith("0000"):
        return ""
    matched = re.match(r"\d{4}-(\d{2}-\d{2})[ T](\d{2}:\d{2})", text)
    if matched:
        return f"{matched.group(1)} {matched.group(2)}"
    return text[:16]


def build_message(items: list[RoomStatus]) -> tuple[str, str]:
    """把本轮新开播的主播合并成一条消息，省推送额度。"""
    count = len(items)
    if count == 1:
        one = items[0]
        title = f"🔴 {one.name} 开播了"
    else:
        title = f"🔴 {count} 位主播同时开播"

    # Server酱标题上限 32 字
    if len(title) > 32:
        title = title[:31] + "…"

    lines = ["## 🔴 开播提醒", ""]
    for idx, item in enumerate(items):
        if idx:
            lines.append("---")
            lines.append("")
        lines.append(f"### {item.name}")
        lines.append("")
        if item.title:
            lines.append(f"> {item.title}")
            lines.append("")
        platform_name = "B站" if item.platform == "bilibili" else "虎牙"
        lines.append(f"- 平台：{platform_name}")
        started = _short_time(item.live_time)
        if started:
            lines.append(f"- 开播时间：{started}")
        if item.online > 0:
            wan = item.online / 10000
            lines.append(f"- 当前人气：{wan:.1f} 万" if wan >= 1 else f"- 当前人气：{item.online}")
        lines.append(f"- [点击进入直播间]({item.url})")
        lines.append("")

    lines.append("")
    lines.append(f"*检测时间：{datetime.now(CST):%Y-%m-%d %H:%M}*")
    return title, "\n".join(lines)


def build_offline_message(items: list[RoomStatus]) -> tuple[str, str]:
    if len(items) == 1:
        title = f"⚫ {items[0].name} 下播了"
    else:
        title = f"⚫ {len(items)} 位主播下播了"
    if len(title) > 32:
        title = title[:31] + "…"

    lines = ["## ⚫ 下播提醒", ""]
    for item in items:
        platform_name = "B站" if item.platform == "bilibili" else "虎牙"
        lines.append(f"- **{item.name}**（{platform_name}）已下播")
    lines.append("")
    lines.append(f"*检测时间：{datetime.now(CST):%Y-%m-%d %H:%M}*")
    return title, "\n".join(lines)


# ---------------------------------------------------------------- 静默时段


def in_quiet_hours(spec: str, now: datetime | None = None) -> bool:
    """spec 形如 "02:00-08:00"，支持跨零点如 "23:30-07:00"。留空表示不静默。"""
    spec = (spec or "").strip()
    if not spec:
        return False
    now = now or datetime.now(CST)
    try:
        start_text, end_text = spec.split("-")
        sh, sm = (int(x) for x in start_text.strip().split(":"))
        eh, em = (int(x) for x in end_text.strip().split(":"))
    except Exception:                                  # noqa: BLE001
        log(f"⚠ quiet_hours 格式不对：{spec}")
        return False

    start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    if start <= end:
        return start <= now < end
    return now >= start or now < end


# ---------------------------------------------------------------- 主流程


def check_once(dry_run: bool = False, force: bool = False) -> int:
    cfg = load_config()
    rooms = normalize_rooms(cfg)
    if not rooms:
        die("config.yaml 里还没有配置任何主播（rooms 为空）")

    settings = cfg.get("settings") or {}
    timeout = float(settings.get("timeout") or 12)
    retry = int(settings.get("retry") or 2)
    notify_offline = bool(settings.get("notify_offline") or False)
    quiet = settings.get("quiet_hours") or ""

    state = load_state()
    results: list[RoomStatus] = []

    log(f"开始检测 {len(rooms)} 个直播间")

    for room in rooms:
        platform = room["platform"]
        fetcher = FETCHER[platform]
        try:
            status = fetcher(room, timeout, retry)
        except Exception as exc:                       # noqa: BLE001
            key_hint = f"{platform}:{room.get('id') or room.get('uid')}"
            log(f"✗ 检测失败（{key_hint}）：{exc}")
            # 检测失败不改状态，避免网络抖动误判成"下播"
            status = RoomStatus(
                key=key_hint, platform=platform,
                rid=str(room.get("id") or room.get("uid") or ""),
                name=(room.get("name") or key_hint),
                live=False, error=str(exc),
            )
            results.append(status)
            continue

        prev = state.get(status.key)
        status.prev_live = None if prev is None else bool(prev.get("live"))
        status.newly_live = bool(status.live and status.prev_live is False)
        status.went_offline = bool((not status.live) and status.prev_live is True)

        flag = "直播中" if status.live else "未开播"
        extra = ""
        if status.newly_live:
            extra = "  ← 新开播"
        elif status.went_offline:
            extra = "  ← 刚下播"
        log(f"  {status.name:<16} {flag}{extra}")

        state[status.key] = {
            "live": status.live,
            "name": status.name,
            "title": status.title,
            "url": status.url,
            "platform": status.platform,
            "updated_at": datetime.now(CST).isoformat(timespec="seconds"),
        }
        results.append(status)

    # ---- 组装推送
    newly = [r for r in results if r.newly_live]
    offline = [r for r in results if r.went_offline]

    # 第一次运行（没有历史状态）不推送，只是把当前状态记下来，
    # 否则刚部署就可能一次性收到一堆"开播"消息。
    first_ever = all(r.prev_live is None for r in results) and not force
    if first_ever and (newly or any(r.live for r in results)):
        log("ℹ 首次运行，只记录状态不推送；下一轮开始才会对比并提醒")

    if newly and in_quiet_hours(quiet):
        log(f"ℹ 当前处于静默时段 {quiet}，开播通知已跳过")
        newly = []

    if newly:
        title, content = build_message(newly)
        notify_all(cfg, title, content, dry_run)

    if offline and notify_offline:
        title, content = build_offline_message(offline)
        notify_all(cfg, title, content, dry_run)

    save_state(state)
    log("本轮结束")
    return 0


def cmd_list() -> int:
    cfg = load_config()
    rooms = normalize_rooms(cfg)
    if not rooms:
        die("config.yaml 里还没有配置任何主播")

    settings = cfg.get("settings") or {}
    timeout = float(settings.get("timeout") or 12)
    retry = int(settings.get("retry") or 2)

    print(f"{'平台':<10}{'房间号':<14}{'主播':<20}{'状态'}")
    print("-" * 60)
    for room in rooms:
        platform = room["platform"]
        try:
            status = FETCHER[platform](room, timeout, retry)
            state_text = "直播中" if status.live else "未开播"
            print(f"{platform:<10}{status.rid:<14}{status.name:<20}{state_text}")
        except Exception as exc:                       # noqa: BLE001
            label = "B站" if platform == "bilibili" else "虎牙"
            print(f"{platform:<10}{room.get('id') or room.get('uid'):<14}"
                  f"{(room.get('name') or '-'):<20}检测失败：{exc}")
    return 0


def cmd_test() -> int:
    cfg = load_config()
    title = "✅ 开播提醒测试"
    content = (
        "## 推送配置成功\n\n"
        "看到这条消息说明你的开播提醒已经能正常推送到微信了。\n\n"
        f"- 发送时间：{datetime.now(CST):%Y-%m-%d %H:%M:%S}\n"
        "- 接下来只要主播开播，你就会收到通知。\n"
    )
    ok = notify_all(cfg, title, content)
    if not ok:
        die("推送失败，请检查 config.yaml 或 GitHub Secrets 里的 key/token")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="虎牙 / B站 主播开播提醒",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python3 alert.py check        检测一轮并推送\n"
            "  python3 alert.py check -n     只看结果不发通知\n"
            "  python3 alert.py list         列出主播当前状态\n"
            "  python3 alert.py test         发一条测试消息\n"
        ),
    )
    sub = parser.add_subparsers(dest="command")

    check_parser = sub.add_parser("check", help="检测一轮")
    check_parser.add_argument("-n", "--dry-run", action="store_true",
                              help="只打印，不真正发送通知")
    check_parser.add_argument("-f", "--force", action="store_true",
                              help="忽略'首次运行不推送'的限制")

    sub.add_parser("list", help="列出主播当前状态")
    sub.add_parser("test", help="发送测试通知")

    args = parser.parse_args()

    if args.command == "check":
        return check_once(dry_run=args.dry_run, force=args.force)
    if args.command == "list":
        return cmd_list()
    if args.command == "test":
        return cmd_test()

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
