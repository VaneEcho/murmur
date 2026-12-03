from __future__ import annotations

import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_OLD_HEADER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\s+周[一二三四五六日天]$")
_DATE_PREFIX_RE = re.compile(r"^\s*(\d{1,2})月(\d{1,2})[日号]")


def clean_tag_name(tag: str) -> str:
    return (tag or "").strip().lstrip("#") or "日记"


def format_diary(body: str, date_str: str, tag: str) -> str:
    """按 `#标签 YYYY-MM-DD 周X\\n\\n正文` 格式拼装日记。"""
    d = date.fromisoformat(date_str)
    weekday = WEEKDAYS[d.weekday()]
    clean_tag = clean_tag_name(tag)
    return f"#{clean_tag} {date_str} {weekday}\n\n{body.strip()}"


def has_diary_tag(content: str, tag: str) -> bool:
    """按空白或文本边界匹配 `#标签`，避免误匹配更长的同类标签。"""
    clean_tag = clean_tag_name(tag)
    pattern = rf"(?:^|\s)#{re.escape(clean_tag)}(?=$|\s)"
    return bool(re.search(pattern, content or ""))


def strip_diary_header(content: str, tag: str) -> str:
    """剥离新旧格式的日记抬头与尾部日记标签，返回纯正文（保留正文中的其他标签）。"""
    clean_tag = clean_tag_name(tag)
    body = (content or "").strip()
    if not body:
        return ""

    first, sep, rest = body.partition("\n")
    first_line = first.strip()
    new_header_re = re.compile(
        rf"^#{re.escape(clean_tag)}\s+\d{{4}}-\d{{2}}-\d{{2}}\s+周[一二三四五六日天]$"
    )
    if new_header_re.fullmatch(first_line) or _OLD_HEADER_RE.fullmatch(first_line):
        body = rest.lstrip("\r\n") if sep else ""

    trailing_tag_re = re.compile(rf"(?:^|\s+)#{re.escape(clean_tag)}\s*$")
    body = trailing_tag_re.sub("", body).rstrip()
    return body


def parse_memo_local_date(memo: dict, tz: ZoneInfo) -> date | None:
    """解析 memo 的 displayTime / createTime 并换算到本地时区日期。"""
    raw = (memo.get("displayTime") or memo.get("createTime") or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).date()


def _extract_header_date(content: str, clean_tag: str) -> str | None:
    first_line = (content or "").lstrip().partition("\n")[0].strip()
    if not first_line:
        return None
    patterns = (
        rf"^#{re.escape(clean_tag)}\s+(\d{{4}}-\d{{2}}-\d{{2}})\s+周[一二三四五六日天]$",
        r"^(\d{4}-\d{2}-\d{2})\s+周[一二三四五六日天]$",
    )
    for pat in patterns:
        m = re.fullmatch(pat, first_line)
        if m:
            try:
                date.fromisoformat(m.group(1))
                return m.group(1)
            except ValueError:
                return None
    return None


def extract_diary_date(memo: dict, tag: str, tz: ZoneInfo) -> tuple[str | None, bool]:
    """提取 memo 归属日期与是否带日记标签，兼容首行日期与旧的无标签 `X月X日` 格式。"""
    clean_tag = clean_tag_name(tag)
    content = memo.get("content", "")
    memo_tags = memo.get("tags") or []
    is_tagged = (clean_tag in memo_tags) or has_diary_tag(content, clean_tag)

    if is_tagged:
        if header_date := _extract_header_date(content, clean_tag):
            return header_date, True
        local_d = parse_memo_local_date(memo, tz)
        return (str(local_d), True) if local_d is not None else (None, False)

    if memo_tags:
        return None, False

    local_d = parse_memo_local_date(memo, tz)
    if local_d is None:
        return None, False

    m = _DATE_PREFIX_RE.match(content)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = local_d.year - 1 if (local_d.month == 1 and month == 12) else local_d.year
        try:
            old_d = date(year, month, day)
            return str(old_d), False
        except ValueError:
            return None, False

    return None, False


def target_utc_timestamp(date_str: str, tz: ZoneInfo) -> str:
    """将目标日期本地中午 12:00 转换为 UTC ISO 字符串，避免跨时区错天。"""
    d = date.fromisoformat(date_str)
    dt = datetime(d.year, d.month, d.day, 12, 0, tzinfo=tz).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
