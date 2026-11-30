from __future__ import annotations

import json
import re
import httpx
from datetime import date as date_cls

LLM_TIMEOUT = 300  # 本地大模型推理可能很慢

SPLIT_INSTRUCTION = """你是日记整理助手。用户提交时的日期是 {today}。{default_instruction}

用户可能在一次口述中讲了多天的内容。请：
1. 根据口述确定每段日期。「昨天」「上周五」以提交时的日期计算。口述可能来回跳日，按所属日期归组，同一天保持口述顺序。如果日期拿不准（如「好像是上周三」「那天」且无明确指代），date 填 null，即使提供了默认日期。在 original 中逐字保留该段原话，在 candidates 中只列有原文依据的候选日期，无法推断就留空。彼此无关的待确认片段分别输出。
2. 对每一天的内容，按用户的整理要求处理文字。text 中不要包含日期或星期的抬头（程序会自动添加）。
3. 重要：text 内部每一件事独占一行，行与行之间用换行符分隔（JSON 字符串中写作 \\n）。绝不要把几件事挤成一段。只有一件事特别长时才在这件事内部换行。

只输出一个 JSON 数组，不要任何其他内容。格式示例（注意 text 里用 \\n 分隔每件事）：
[{{"date": "2026-06-03", "text": "上午开监测车去看了考场。\\n中午跟老李在平沙吃了麦当劳。\\n下午开会定了高考保障方案。"}}]

待确认片段示例：{{"date": null, "text": "下午开了例会。", "original": "好像上周三下午开了例会", "candidates": ["2026-05-27"]}}。"""


# base_root -> 是否支持 Ollama 原生接口（首次调用探测后缓存）
_native_ollama: dict = {}


async def _chat(messages: list, url: str, api_key: str, model: str, think: bool = False) -> str:
    """优先走 Ollama 原生 /api/chat；非 Ollama 接口自动回落到 OpenAI 兼容端点。"""
    auth = {"Authorization": f"Bearer {api_key}"} if api_key.strip() else {}
    headers = {**auth, "Content-Type": "application/json"}
    base = url.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    root = base[:-3] if base.endswith("/v1") else base

    async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
        if _native_ollama.get(root, True):
            try:
                resp = await client.post(
                    f"{root}/api/chat",
                    json={"model": model, "think": think, "stream": False, "messages": messages},
                    headers=headers,
                )
                if resp.status_code == 200:
                    _native_ollama[root] = True
                    return resp.json()["message"]["content"].strip()
                _native_ollama[root] = False
            except httpx.HTTPError:
                _native_ollama[root] = False

        body: dict = {"model": model, "messages": messages}
        if not think:
            body["thinking"] = {"type": "disabled"}
        resp = await client.post(f"{base}/chat/completions", json=body, headers=headers)
        resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"].strip()


async def list_models(url: str, api_key: str) -> list[str]:
    """拉取 OpenAI 兼容接口的可用模型列表。"""
    base = url.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    headers = {"Authorization": f"Bearer {api_key}"} if api_key.strip() else {}
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{base}/models", headers=headers)
        resp.raise_for_status()
    data = resp.json().get("data", [])
    return sorted(m["id"] for m in data if m.get("id"))


def _strip_fences(s: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", s.strip())


def _build_user_prompt(content: str, date: str, prompt_template: str, glossary: str) -> str:
    user_prompt = prompt_template.replace("{content}", content).replace("{date}", date)
    if glossary.strip():
        user_prompt += (
            "\n\n以下是常用词表（人名、地名、专有名词等）。原文来自语音输入，"
            "如出现与词表中条目同音或近音的错字，请校正为词表中的写法：\n"
            + glossary.strip()
        )
    return user_prompt


async def split_and_polish(
    content: str,
    default_date: str,
    prompt_template: str,
    url: str,
    api_key: str,
    model: str,
    glossary: str = "",
    think: bool = False,
    use_default: bool = True,
    submitted_on: str | None = None,
) -> list[dict]:
    """整理口述，给无法确定日期的片段保留原话与候选日期。"""
    instruction = (f"用户指定 {default_date} 作为没有任何日期线索时的默认日期。" if use_default
                   else "用户未指定默认日期。没有任何日期线索的片段也应当填 null。")
    system_prompt = SPLIT_INSTRUCTION.format(today=submitted_on or str(date_cls.today()), default_instruction=instruction)
    user_prompt = _build_user_prompt(content, default_date if use_default else "待确认", prompt_template, glossary)
    reply = await _chat(
        [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        url, api_key, model, think=think,
    )
    try:
        data = json.loads(_strip_fences(reply))
        if not isinstance(data, list) or not data:
            raise ValueError("期望非空数组")
        entries = []
        for item in data:
            text = (item.get("text") or "").strip()
            if not text:
                raise ValueError("日记正文为空")
            if item.get("date") is not None:
                entries.append({"date": date_cls.fromisoformat(item["date"]).isoformat(), "text": text})
                continue
            candidates = []
            for candidate in _clean_list(item.get("candidates")):
                try:
                    candidates.append(date_cls.fromisoformat(candidate).isoformat())
                except ValueError:
                    continue
            original = (item.get("original") or "").strip()
            entries.append({"date": None, "text": text, "original": original if original and original in content else content,
                            "candidates": list(dict.fromkeys(candidates))[:5]})
    except (ValueError, AttributeError, TypeError) as e:
        raise ValueError("模型没有返回有效的按天日记") from e
    dated = _merge_same_date([entry for entry in entries if entry["date"]])
    return sorted(dated, key=lambda entry: entry["date"]) + [entry for entry in entries if not entry["date"]]


async def order_day(content: str, url: str, api_key: str, model: str, think: bool) -> str:
    lines = [line for line in content.splitlines() if line.strip()]
    numbered = "\n".join(f"{i + 1}. {line}" for i, line in enumerate(lines))
    prompt = ("将这一天的日记按明确提到的时间从早到晚排序，没时间线索的保留相对顺序。"
              "不要改字或推断时间。只有内容完全相同的重复行才可以略去。"
              "只返回由原始行号组成的 JSON 数组，例如 [2,1,3]。\n\n" + numbered)
    try:
        order = json.loads(_strip_fences(await _chat([{"role": "user", "content": prompt}],
                                                    url, api_key, model, think)))
        if not isinstance(order, list) or any(type(i) is not int or not 1 <= i <= len(lines) for i in order):
            raise ValueError
        ordered = [lines[i - 1] for i in dict.fromkeys(order)]
        if set(ordered) != set(lines):
            raise ValueError
    except (ValueError, TypeError) as e:
        raise ValueError("模型未返回完整的整理顺序，旧正文仍可编辑") from e
    return "\n".join(ordered)


CLASSIFY_INSTRUCTION = """你是笔记整理助手。下面是笔记软件里的一条旧记录，发布日期是 {created}（可能是后来补写的，这个日期不可信，但年份可以参考）。

请判断类型并输出 JSON 对象：

- "type": 四选一。"diary"＝流水账/日记，以「X月X日」「X月X日，周X」这类日期开头的几乎都是日记；"note"＝知识、心得、备忘、摘抄、链接类笔记；"password"＝账号、密码、密钥、卡号类敏感信息；"other"＝无法明确判断

- "entries": 仅 diary 时输出，其他类型为 []。一条记录可能一次补写了好几天的内容，请按天拆分成数组：[{{"date": "YYYY-MM-DD", "text": "..."}}, ...]
  - date：用正文里写的日期；只写了月日（如「6月4日」）时用发布日期 {created} 的年份补全；完全没写日期则为 null，不要拿发布日期当记录日期
  - text：该天内容的轻度整理。只做三件事：改正语音输入的错字同音字、理顺明显不通的语句、每件事独占一行（行与行用换行符分隔，JSON 字符串中写作 \\n，如 "找到了站点掉线的原因。\\n手机换了套餐。"，绝不要挤成一段）。保留原本的口语说法，不要改成书面语或公文腔（例如「中午应该是有炸鸡腿」最多理顺成「中午吃了炸鸡腿」，绝不能写成「午餐摄入了炸鸡腿」）。不增加、不删减、不脑补。去掉开头的日期和星期（程序会另行添加）

- "tags": 仅 note 和 password 时输出 1~3 个内容标签，方便日后点标签查找。标签用中文（产品名等专有名词除外）。粒度适中：「证书」「网络配置」这种可以；「知识」「work」太宽泛；「2024年6月办公室路由器改造」太细。优先从已有标签里选：{existing_tags}。没有合适的可以新造。diary 为 []

- "terms": 人名，以及容易被语音输入法写错的专有名词（特定地名、公司名、系统名）。不收普通词汇。没有则 []

只输出 JSON 对象，不要任何其他内容。

记录正文：
{content}"""


def _merge_same_date(entries: list[dict]) -> list[dict]:
    """小模型常把同一天的内容按话题拆成多条，按日期合并兜底（None 视为同一组）。"""
    merged: dict = {}
    order = []
    for e in entries:
        d = e.get("date")
        if d in merged:
            merged[d]["text"] += "\n" + e["text"]
        else:
            merged[d] = {"date": d, "text": e["text"]}
            order.append(d)
    return [merged[d] for d in order]


def _clean_list(v) -> list[str]:
    if not isinstance(v, list):
        return []
    return [str(x).strip() for x in v if str(x).strip()]


async def classify_memo(
    content: str,
    created: str,
    existing_tags: str,
    url: str,
    api_key: str,
    model: str,
    think: bool = False,
) -> dict:
    """对一条旧 memo 分类。返回 {type, entries: [{date, text}], tags, terms}。"""
    prompt = CLASSIFY_INSTRUCTION.format(
        created=created, content=content,
        existing_tags=existing_tags or "（暂无）",
    )
    reply = await _chat([{"role": "user", "content": prompt}], url, api_key, model, think=think)
    try:
        data = json.loads(_strip_fences(reply))
        t = data.get("type")
        if t not in ("diary", "note", "password", "other"):
            t = "other"
        entries = []
        for e in (data.get("entries") or []):
            if not isinstance(e, dict):
                continue
            d = e.get("date")
            if d:
                try:
                    date_cls.fromisoformat(d)
                except ValueError:
                    d = None
            text = (e.get("text") or "").strip()
            if text:
                entries.append({"date": d, "text": text})
        return {
            "type": t,
            "entries": _merge_same_date(entries),
            "tags": _clean_list(data.get("tags"))[:3],
            "terms": _clean_list(data.get("terms")),
        }
    except (json.JSONDecodeError, AttributeError, TypeError):
        return {"type": "other", "entries": [], "tags": [], "terms": []}

