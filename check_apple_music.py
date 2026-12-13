#!/usr/bin/env python3
"""
Apple Music 上架检查脚本（GitHub Actions 运行）
读取 songs.json -> 查是否上架 -> 上架就发 Telegram 通知。
聊天指令由 Cloudflare Worker 处理，不在这里。
"""

import json
import os
import re
import subprocess
import time
import unicodedata
from urllib.parse import quote_plus

import opencc
import requests
from bs4 import BeautifulSoup

SONGS_FILE = "songs.json"
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

# 非正式版本的关键词
EXCLUDE_KEYWORDS = [
    "live", "remix", "instrumental", "karaoke", "demo", "unplugged", "concert",
    "伴奏", "伴唱", "纯音乐", "现场", "演唱会", "音乐会版", "精简版",
]

_converter = opencc.OpenCC("t2s")


def simplify(text):
    """繁转简、全角转半角、转小写（保留空格）"""
    return unicodedata.normalize("NFKC", _converter.convert(text)).lower()


def normalize(text):
    return re.sub(r"\s+", "", simplify(text))


def base_title(title):
    """去掉括号和 " - " 后缀，如「遇到 (国语版)」->「遇到」"""
    text, n = simplify(title), 1
    while n:  # 括号可能套着括号，从里往外删
        text, n = re.subn(r"\s*[(\[【][^()\[\]【】]*[)\]】]", "", text)
    return re.sub(r"\s+", "", re.split(r"\s+-\s+", text)[0])


def has_keyword(text, kw):
    # 英文关键词要求前后不是字母，避免 Alive、Oliver 被当成 live
    if kw.isascii():
        return re.search(rf"(?<![a-z]){kw}(?![a-z])", text) is not None
    return kw in text


def is_match(item, song, artist):
    title, wanted = simplify(item["title"]), simplify(song)
    # 你要找的歌名本身带某个关键词时，这个词不参与过滤
    if any(has_keyword(title, kw) and not has_keyword(wanted, kw) for kw in EXCLUDE_KEYWORDS):
        return False

    # 歌名要完全一致（可忽略标题后缀），避免《遇到》匹配到《遇到你》
    if normalize(song) not in (normalize(item["title"]), base_title(item["title"])):
        return False

    # 合唱：任意一位歌手对得上就算
    parts = re.split(r"[,、&/×]|\s+(?:x|feat\.?|ft\.?)\s+", simplify(artist))
    found = normalize(item["artist"])
    return any(normalize(p) in found for p in parts if p.strip())


def artwork_url_from_web(item):
    """从网页搜索结果里取封面图，换成 1200x1200 的大图；没有就返回空。"""
    art = item.get("artwork") or {}
    url = (art.get("dictionary") or {}).get("url") or art.get("url") or ""
    if not url:
        return ""
    return url.replace("{w}", "1200").replace("{h}", "1200").replace("{c}", "bb").replace("{f}", "jpg")


def search_apple_music_web(song, artist, country):
    """网页版搜索：返回搜索到的歌曲列表。网页打不开或结构变了就抛异常（不能当成"没上架"）"""
    url = f"https://music.apple.com/{country}/search?term={quote_plus(f'{artist} {song}')}"
    resp = requests.get(url, headers={"User-Agent": UA}, timeout=20)
    resp.raise_for_status()
    resp.encoding = "utf-8"

    tag = BeautifulSoup(resp.text, "html.parser").find("script", id="serialized-server-data")
    if not tag:
        raise ValueError("苹果网页里找不到数据，可能改版了")

    data = json.loads(tag.text)
    try:
        inner = data["data"] if isinstance(data, dict) else data
        sections = inner["sections"] if isinstance(inner, dict) else inner[0]["data"]["sections"]
    except (KeyError, IndexError, TypeError):
        raise ValueError("苹果网页数据结构变了") from None

    results = []
    for sec in sections:
        if "song" not in sec.get("id", ""):
            continue
        for item in sec.get("items", []):
            links = item.get("subtitleLinks") or [{}]
            results.append({
                "title": item.get("title", ""),
                "artist": links[0].get("title", ""),
                "url": (item.get("contentDescriptor") or {}).get("url", ""),
                "artwork": artwork_url_from_web(item),
            })
        break
    return results


def search_itunes(song, artist, country):
    """官方 iTunes 搜索接口：返回搜索到的歌曲列表。只用于非大陆区。"""
    resp = requests.get(
        "https://itunes.apple.com/search",
        params={"term": f"{artist} {song}", "country": country,
                "media": "music", "entity": "song", "limit": 20},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    results = []
    for item in data.get("results", []):
        art = (item.get("artworkUrl100") or "").replace("100x100bb", "1200x1200bb")
        results.append({
            "title": item.get("trackName", ""),
            "artist": item.get("artistName", ""),
            "url": item.get("trackViewUrl", ""),
            "artwork": art,
        })
    return results


def search_apple_music(song, artist, country):
    """按国区分流：大陆区只能用网页搜索（实测 iTunes 接口对 cn 一律返回 0 条）；
    其他区先走官方 iTunes 接口，接口出错或没结果再退回网页搜索。"""
    if country == "cn":
        return search_apple_music_web(song, artist, country)
    try:
        results = search_itunes(song, artist, country)
    except Exception:
        return search_apple_music_web(song, artist, country)
    if results:
        return results
    return search_apple_music_web(song, artist, country)


def search_with_retry(*args):
    try:
        return search_apple_music(*args)
    except Exception:
        time.sleep(5)
        return search_apple_music(*args)


def send_telegram(text, **extra):
    resp = requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT_ID, "text": text, **extra},
        timeout=15,
    )
    resp.raise_for_status()


def escape_html(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def send_photo(item):
    resp = requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
        json={
            "chat_id": TG_CHAT_ID,
            "photo": item["artwork"],
            "caption": f'{item["title"]} - {item["artist"]}',
            "reply_markup": {"inline_keyboard": [[
                {"text": "🎵 去 Apple Music 听", "url": item["url"]},
            ]]},
        },
        timeout=15,
    )
    resp.raise_for_status()


def notify_found(item):
    # 优先发封面大图 + 按钮；没有封面或发图失败就退回文字，保证通知不丢
    if item.get("artwork") and item.get("url"):
        try:
            send_photo(item)
            return
        except Exception as e:
            print(f"[封面发送失败，改发文字] {type(e).__name__}")
    # 隐藏链接只用来带出下面的歌曲卡片
    send_telegram(
        f'{escape_html(item["title"])} - {escape_html(item["artist"])}'
        f'<a href="{escape_html(item["url"])}">&#8203;</a>',
        parse_mode="HTML",
    )


def song_key(entry):
    """跟 Cloudflare Worker 那边的 songKey 一致：国区 + 歌手 + 歌名（归一化后）。"""
    return f"{entry.get('country', 'cn')}:{normalize(entry.get('artist', ''))}:{normalize(entry.get('song', ''))}"


def save_merged(songs):
    """写回前重新读一遍 songs.json，把本次的已通知标记合并到最新版本上再写。

    检查进行中有人在 Telegram 加歌/删歌，也不会被这次写回盖掉；
    新加的歌原样保留，删掉的歌不会复活。
    最新文件读不出来或格式坏了就直接报错，绝不拿旧数据覆盖。
    """
    notified = {song_key(s): s for s in songs if s.get("notified")}
    # 仓库是开跑时下载的，要先拉一次，才读得到检查期间在电报里做的改动
    subprocess.run(["git", "pull", "--ff-only"], check=False)
    with open(SONGS_FILE, encoding="utf-8") as f:
        fresh = json.load(f)
    if not isinstance(fresh, list):
        raise ValueError("songs.json 格式坏了，拒绝写回")
    merged_changed = False
    for entry in fresh:
        old = notified.get(song_key(entry))
        if old is not None and not entry.get("notified"):
            entry["notified"] = True
            if old.get("matched_title"):
                entry["matched_title"] = old["matched_title"]
            merged_changed = True
    if merged_changed:
        with open(SONGS_FILE, "w", encoding="utf-8") as f:
            json.dump(fresh, f, ensure_ascii=False, indent=2)


def main():
    if not os.path.exists(SONGS_FILE):
        return
    with open(SONGS_FILE, encoding="utf-8") as f:
        songs = json.load(f)

    changed = False
    pending = [s for s in songs if not s.get("notified")]
    failed, errors, empty = [], [], 0

    for entry in pending:
        song, artist, country = entry["song"], entry["artist"], entry.get("country", "cn")
        name = f"{artist} - {song}（{country}）"
        try:
            results = search_with_retry(song, artist, country)
        except Exception as e:
            print(f"[查询出错] {name}：{e}")
            failed.append(entry)
            errors.append(str(e))
            continue

        empty += not results
        match = next((r for r in results if is_match(r, song, artist)), None)
        if not match:
            print(f"[暂未上架] {name}")
            continue

        try:
            notify_found(match)
        except Exception as e:
            # 发送失败就不标记，下次再发；不影响其他歌
            print(f"[通知发送失败] {name}：{type(e).__name__}")
            continue
        print(f"[已通知] {name}")
        entry["notified"] = True
        entry["matched_title"] = match["title"]
        changed = True

    # 故障提醒：半数以上查询出错，或 3 首以上全部搜不到任何结果
    reason = ""
    if len(failed) * 2 > len(pending):
        reason = f"{len(failed)}/{len(pending)} 首查询出错：{errors[0][:200]}"
    elif len(pending) >= 3 and empty == len(pending):
        reason = "所有歌都搜不到任何结果，苹果网页可能改版了"
    if reason:
        try:
            send_telegram(f"⚠️ 上架监听可能坏了\n{reason}")
        except Exception as e:
            print(f"[提醒发送失败] {type(e).__name__}")

    if changed:
        # 先合并再写回：在 Telegram 加歌/删歌发生在检查进行中时也不丢
        save_merged(songs)


if __name__ == "__main__":
    main()
