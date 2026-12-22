"""Refresh reviewed TFT boards using only public, ranked TFTUp statistics."""
import copy
import datetime as dt
import json
import math
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")
SOURCE = "https://tftup.com/zh-CN/meta-comps-tier-list?rank=e-c"
PUBLIC = "https://6bznbrg286-art.github.io/tft-guide/guide.json"
GUIDE = Path("guide.json")
STATS = re.compile(
    r"平均([\d,]+)场对局([1-8](?:\.\d{1,2})?)前四(\d{1,3}(?:\.\d+)?)%"
    r"登顶(\d{1,3}(?:\.\d+)?)%"
)


def require(test, message):
    if not test:
        raise ValueError(message)


def download(url):
    req = Request(url, headers={"User-Agent": "TFTGuide/1.0 (+https://github.com/6bznbrg286-art/tft-guide)",
                                "Accept-Language": "zh-CN,zh;q=0.9"})
    with urlopen(req, timeout=25) as response:
        require(urlsplit(response.url).hostname == urlsplit(url).hostname, "Unexpected redirect")
        body = response.read(12000001)
        require(len(body) <= 12000000, "Unexpected response size")
        return body.decode("utf-8-sig")


class Rankings(HTMLParser):
    """Only read visible headings, image labels and definition lists, never scripts."""
    def __init__(self):
        super().__init__()
        self.rows = []
        self.bands = []
        self.invalid_metrics = 0
        self.head = []
        self.heading = []
        self.level = self.card = self.tag = self.ignore = None
        self.stats = []

    def handle_starttag(self, name, attrs):
        if self.ignore:
            return
        if name in ("script", "style", "noscript", "template"):
            self.ignore = name
            return
        attr = dict(attrs)
        if name in ("h2", "h3"):
            self.tag, self.heading, self.card = name, [], None
            if name == "h3" and self.level:
                self.card = dict(tier=self.level, pictures=[], slug="")
        if self.card is None:
            return
        if self.tag == "h3" and name == "a":
            link = urlsplit(attr.get("href") or "").path.rstrip("/")
            if "/meta-comps-tier-list/" in link:
                self.card["slug"] = link.split("/")[-1]
        if name == "img" and attr.get("alt"):
            self.card["pictures"].append(attr["alt"].strip())
        if name == "dl":
            self.stats = []
            self.tag = "dl"

    def handle_endtag(self, name):
        if self.ignore:
            if name == self.ignore:
                self.ignore = None
            return
        if name != self.tag:
            return
        self.tag = None
        if name == "h2":
            title = "".join(self.heading).strip()
            if re.fullmatch(r"(?:T[0-9][+-]?|S\+)", title):
                self.bands.append(title)
            # The public guide has four grades. Keep both extremes in range.
            self.level = {"S+": "S", "T0": "S", "T1": "A", "T2": "B", "T3": "C", "T4": "C"}.get(title)
        elif name == "dl" and self.card:
            result = STATS.search(re.sub(r"\s+", "", "".join(self.stats)))
            if not result:
                self.invalid_metrics += 1
            if result and self.card["slug"]:
                pop, avg, top, win = result.groups()
                count = int(pop.replace(",", ""))
                if 100 <= count <= 100000000 and 1 <= float(avg) <= 8 and 0 <= float(win) <= float(top) <= 100:
                    self.card.update(pop=f"{count:,}", avg=f"{float(avg):.2f}",
                                     top=f"{float(top):.1f}", win=f"{float(win):.1f}")
                    self.rows.append(self.card)
            self.card = None

    def handle_data(self, value):
        if self.ignore:
            return
        if not self.rows and len(self.head) < 2000:
            self.head.append(value)
        if self.tag == "dl":
            self.stats.append(value)
        if self.tag in ("h2", "h3"):
            self.heading.append(value)


def read_rankings(html, meta):
    parser = Rankings()
    parser.feed(html)
    parser.close()
    head = re.sub(r"\s+", "", "".join(parser.head))
    patch = re.search(r"(\d{1,3}\.\d{1,3}[a-z]?)版本", head)
    require(patch and "云顶之弈版本阵容梯度表" in head, "Ranked page title missing")
    require(patch[1] == meta["patch"] and int(patch[1].split(".")[0]) == meta["season"],
            "Patch changed to " + patch[1] + ". Awaiting verified patch and roster review.")
    require("翡翠及以上" in head and "7天" in head and ("全部地区" in head or "地区全部" in head),
            "Rank, region or time window changed")
    total = re.search(r"已分析([\d,.]+[万亿]?)个阵容", head)
    require(len(parser.rows) >= 2, "No usable board metrics, check the public ranking layout")
    print("Tiers:", parser.bands, "Unparsed metrics:", parser.invalid_metrics)
    return parser.rows, total[1] if total else None


def lineup(row, known):
    names, gear = [], {}
    for picture in row["pictures"]:
        name = picture.split("（")[0] if picture not in known else picture
        if name in known:
            names.append(name)
            gear[name] = []
        elif names:
            gear[names[-1]].append(picture)
    return names, gear


def find_board(squad, rows, known):
    # A champion can carry several different comps. Neither the name nor the tier is a key.
    choices = []
    for row in rows:
        names, gear = lineup(row, known)
        if not names or names[0] != squad["units"][0] or sorted(names) != sorted(squad["units"]):
            continue
        if row["slug"] == squad["url"]:
            return row, gear
        if re.fullmatch(r"[a-z0-9-]{3,120}", row["slug"]):
            choices.append((row, gear))
    return choices[0] if len(choices) == 1 else (None, None)


def adapt_gear(squad, gear, recipes):
    # Keep build order and all authored tips. Never replace an item named in a tip.
    prose = json.dumps([squad[k] for k in ("intro", "hint", "pivot", "steps", "tip")], ensure_ascii=False)
    for i, unit in enumerate(squad["units"][:squad["original"]]):
        old = squad["gear"][i]
        items = gear[unit]
        if len(items) != 3 or any(item not in recipes for item in items):
            continue
        rest = list(items)
        slots = []
        for j, item in enumerate(old):
            if item in rest:
                rest.remove(item)
            else:
                slots.append(j)
        if not slots or any(word in prose for j in slots for word in [old[j], *recipes[old[j]][1:]]):
            continue
        if any(i * 3 + j in squad["first"] for j in slots):
            continue
        for index, item in zip(slots, rest):
            old[index] = item


def update(source, html, now):
    data = copy.deepcopy(source)
    meta = data["meta"]
    rows, total = read_rankings(html, meta)
    missed, matched = [], 0
    for squad in data["squads"]:
        row, gear = find_board(squad, rows, data["championInfo"])
        if not row:
            same_link = [r for r in rows if r["slug"] == squad["url"]]
            same_carry = [r for r in rows if squad["units"][0] in lineup(r, data["championInfo"])[0][:1]]
            print(f"Review board {squad['i']} | matching links: {len(same_link)} | carry matches: {len(same_carry)}")
            missed.append(squad["name"])
            continue
        matched += 1
        for key in ("tier", "pop", "avg", "top", "win"):
            squad[key] = row[key]
        squad["url"] = row["slug"]
        adapt_gear(squad, gear, data["gears"])
    print(f"{meta['patch']} | {len(rows)} ranked rows | {matched}/{len(data['squads'])} exact board matches")
    require(matched >= max(2, math.ceil(len(data["squads"]) * 0.75)), "Too many changed boards, keep last good release")
    if missed:
        print("::warning::Some teams need a lineup review. Their previous data was retained.")
    # Values may drop once the 7-day sample starts rolling. Retry a suspicious
    # all-board regression once, then allow a fresh next-slot sample.
    previous = meta.get("rankedAt")
    recent = previous and (now - dt.datetime.fromisoformat(previous)) < dt.timedelta(hours=6)
    if recent and matched == len(data["squads"]) and all(
            int(new["pop"].replace(",", "")) < int(old["pop"].replace(",", ""))
            for new, old in zip(data["squads"], source["squads"])):
        raise ValueError("All samples shrank. Check source freshness before replacing the guide.")
    if source["squads"] == data["squads"] and meta.get("rankedPending", []) == missed:
        return source
    meta["rankedPending"] = missed
    stamp = now.astimezone(LONDON)
    meta["date"] = stamp.date().isoformat()
    meta["revision"] = max(meta["revision"] + 1, int(stamp.strftime("%Y%m%d%H%M")))
    meta["rankedAt"] = stamp.isoformat(timespec="seconds")
    count = f"（全榜约 {total} 条记录）" if total else ""
    count = re.sub(r"([0-9])([万亿])", r"\1 \2", count)
    note = "以下阵容暂用上次样本：" + "、".join(missed) + "。" if missed else ""
    meta["sample"] = (f"TFTUp 全地区标准排位榜{count}，统计最近 7 天内该补丁的翡翠及以上对局。"
                      f"英国时间 {stamp:%m 月 %d 日 %H:%M} 核对，样本数见阵容详情。{note}")
    return data


def public_copy():
    try:
        return json.loads(download(PUBLIC + "?check=" + str(time.time_ns())))
    except (OSError, ValueError):
        return None


def report(text):
    print(text, flush=True)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            print(text + "\n", file=stream)


def prepare():
    now = dt.datetime.now(LONDON)
    before = json.loads(GUIDE.read_text(encoding="utf-8"))
    require(before["schema"] == 1, "Unsupported guide schema")
    previous = before["meta"].get("rankedAt")
    partial = before["meta"].get("rankedPending") or "暂用上次样本" in before["meta"]["sample"]
    if previous and not partial and os.environ.get("SLOT_RETRY") == "true":
        slot = now.replace(hour=20 if now.hour >= 20 else 8, minute=0, second=0, microsecond=0)
        if dt.datetime.fromisoformat(previous) >= slot and public_copy() == before:
            report("本时段数据已上线，跳过重复抓取。")
            return
    for attempt in range(3):
        try:
            result = update(before, download(SOURCE), now)
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(10 * (attempt + 1))
    changes = sum(s != t for s, t in zip(before["squads"], result["squads"]))
    report(f"英国时间 {now:%Y-%m-%d %H:%M} · 版本 {before['meta']['patch']} · {changes} 套数据变化")
    if result != before:
        GUIDE.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def gh(*args, payload=None):
    import subprocess
    raw = subprocess.check_output(["gh", "api", *args], input=payload)
    return json.loads(raw) if raw.strip() else {}


def publish():
    import base64
    import subprocess
    repo = "6bznbrg286-art/tft-guide"
    require(os.environ.get("GITHUB_REPOSITORY") == repo and os.environ.get("GITHUB_REF") == "refs/heads/main",
            "Publishing is only allowed on the guide's main branch")
    path = f"repos/{repo}/contents/guide.json"
    old = subprocess.check_output(["git", "show", "HEAD:guide.json"])
    new = GUIDE.read_bytes()
    data = json.loads(new)
    require(len(new) < 800000, "Guide size exceeds the client limit")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD:guide.json"], text=True).strip()
    require(gh(path + "?ref=main")["sha"] == sha, "Another update landed. Leave it intact and retry later.")
    if old != new:
        rev = data["meta"]["revision"]
        require(rev > json.loads(old)["meta"]["revision"], "Revision must advance")
        payload = {"branch": "main", "sha": sha, "message": f"更新排位阵容统计及装备 · {rev}",
                   "content": base64.b64encode(new).decode("ascii")}
        change = gh("-X", "PUT", path, "--input", "-", payload=json.dumps(payload).encode())
        report("提交 " + change["commit"]["sha"][:12])
    elif public_copy() == data:
        report("仓库与公开网站一致，无需重新发布。")
        return
    # The Actions token does not start a Pages build on branch push.
    # Rebuild also repairs a previous successful commit followed by a failed deployment.
    for i in range(18):
        if i in (0, 10):
            try:
                gh("-X", "POST", f"repos/{repo}/pages/builds")
            except subprocess.CalledProcessError:
                print("::warning::Build request was not accepted. Checking the existing deployment.")
        time.sleep(12)
        live = public_copy()
        if live == data:
            report(f"已核验公开站点 · {data['meta']['patch']} · {data['meta']['revision']}")
            return
        if live and live.get("meta", {}).get("revision", 0) > data["meta"]["revision"]:
            require(json.loads(base64.b64decode(gh(path + "?ref=main")["content"])) == live,
                    "Unexpected newer version on Pages")
            report("另一份更新的数据已上线并与主分支一致。")
            return
    raise RuntimeError("The public guide did not catch up with main. Check Pages deployment.")


if __name__ == "__main__":
    {"prepare": prepare, "publish": publish}[sys.argv[1]]()
