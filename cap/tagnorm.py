# -*- coding: utf-8 -*-
"""上游回复的标签归一化（<analysis> / <summary>）。

## 为什么需要

`main-auto` 实际路由到的 `qwen-finetune-Dpo-1020` 是腾讯自己的 DPO 微调，
训练轨迹的格式就是：

    <analysis>
    ……（整段自我分析 / 规划）
    </analysis>
    <summary>
    ……（最终答复）
    </summary>

两个后果（2026-11-27 实测）：

  · **格式会自我传染**：只要上下文里出现过一次这种回复（哪怕只有一轮），
    后面每轮都照抄；`</summary>` 写完模型就认为「答完了」，直接 stop ——
    客户端看到的就是「一大段文本，然后会话停住」。
  · **正文被吃光**：不给标签时它也会把预算全花在 reasoning 上（实测 1 万～1.3 万
    token），正文为空 + `finish_reason=length`，同样是「一大截然后没了」。

这里只做**输出侧**归一化，不改请求（加系统指令会干扰正常开发）：

  · `<analysis>…</analysis>`  → 抽出来当「思考」，交给调用方（默认并入 reasoning_content）
  · `<summary>…</summary>`    → 剥掉标签，内容留在正文
  · 被截断、没闭合的 `<analysis>` → 从它开始整段算思考（正文宁缺勿污染）

标签会被 SSE 切在两块之间（`<ana` + `lysis>`），所以流式用 `Stripper`
这个带缓冲的增量状态机，而不是对每块单独跑正则。
"""
import re

_OPEN = re.compile(r"<analysis(?:\s[^>]*)?>", re.I)
_CLOSE = re.compile(r"</analysis\s*>", re.I)
_SUM_OPEN = re.compile(r"<summary(?:\s[^>]*)?>", re.I)
_SUM_CLOSE = re.compile(r"</summary\s*>", re.I)
_ANY = re.compile(r"</?analysis(?:\s[^>]*)?>|</?summary(?:\s[^>]*)?>", re.I)

# 「可能是某个标签的前半截」的全部前缀来源。流式必须扣住这些尾巴，
# 否则 `<ana` 会先被当正文发出去，下一块 `lysis>` 就对不上了。
_TAG_HEADS = ("<analysis", "</analysis", "<summary", "</summary")
_CLOSE_HEADS = ("</analysis",)


def _partial_tail(text, heads):
    """返回结尾「可能是标签开头」的字符数（要扣住不发）。"""
    low = text.lower()
    longest = max(len(h) for h in heads)
    for n in range(min(longest, len(low)), 0, -1):
        tail = low[-n:]
        for h in heads:
            if h.startswith(tail):
                return n
    return 0


def _strip_summary(text):
    if "<" not in text:
        return text
    return _SUM_CLOSE.sub("", _SUM_OPEN.sub("", text))


def clean(text):
    """一次性（非流式）归一化，返回 (正文, 思考)。

    正文里不会再有 analysis/summary 标签；思考可能为空串。
    """
    if not isinstance(text, str) or "<" not in text:
        return text, ""
    thoughts = []

    def take(m):
        thoughts.append(m.group(1))
        return ""

    body = re.sub(r"<analysis(?:\s[^>]*)?>(.*?)</analysis\s*>", take, text,
                  flags=re.I | re.S)
    body = _strip_summary(body)

    # 没闭合的 <analysis>：多半是 max_tokens 截断，剩下的都算思考
    m = _OPEN.search(body)
    if m:
        thoughts.append(body[m.end():])
        body = body[:m.start()]
    body = _ANY.sub("", body)

    body = body.strip()
    think = "\n".join(t.strip() for t in thoughts if t and t.strip())
    return body, think


def clean_keep_summary(text):
    """压缩（summarization）请求专用：只把 <analysis> 抽成思考，<summary> 原样保留。

    Claude Code 的 /compact 会把「Your task is to create a detailed summary of the
    conversation so far … wrap your analysis in <analysis> tags」发过来，模型按模板
    输出 `<analysis>…</analysis><summary>…</summary>` —— 这时标签是**协议的一部分**，
    不能被剥掉（CC 靠 <summary> 定位摘要）。但 <analysis> 动辄两三万字，留在正文里
    就是用户看到的那面「标签墙」，所以照样挪进思考通道。

    返回 (正文, 思考)，正文里保留 <summary> 标签。
    """
    if not isinstance(text, str) or "<" not in text:
        return text, ""
    thoughts = []

    def take(m):
        thoughts.append(m.group(1))
        return ""

    body = re.sub(r"<analysis(?:\s[^>]*)?>(.*?)</analysis\s*>", take, text,
                  flags=re.I | re.S)
    m = _OPEN.search(body)
    if m:                      # 没闭合：剩下的都算思考
        thoughts.append(body[m.end():])
        body = body[:m.start()]
    body = _CLOSE.sub("", body).strip()
    think = "\n".join(t.strip() for t in thoughts if t and t.strip())
    return body, think


# 压缩请求的识别指纹：Claude Code 的 /compact 模板原文（实测 2.1.325 二进制里就是这个）。
_SUMMARIZE_HINTS = (
    "create a detailed summary of the conversation so far",
    "wrap your analysis in <analysis> tags",
)


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text") or "" for b in content
                        if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def is_summarization(messages):
    """这次请求是不是「压缩对话」？

    只看 system 和最后一条 user —— 模板位于其中之一，而历史正文不会误命中。
    """
    if not isinstance(messages, list) or not messages:
        return False
    probes = [_text_of(m.get("content")) for m in messages
              if isinstance(m, dict) and m.get("role") == "system"]
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            probes.append(_text_of(m.get("content")))
            break
    for t in probes:
        if not t:
            continue
        low = t.lower()
        for h in _SUMMARIZE_HINTS:
            if h in low:
                return True
    return False


def clean_history(messages, also_reasoning=True):
    """请求入口归一化：把历史 assistant 消息里的 <analysis>/<summary> 剥掉。

    光在出口剥离不够——一旦这种格式进过对话，历史里就一直带着标签，模型
    「照抄上文」的倾向会让它每轮再吐一遍（2026-11-27 实测：一条带标签的
    assistant 历史 → 输出 86 字全是标签 + 一句话就 stop）。在进上游之前把
    历史洗干净，才能切断传染链；不影响 system / user / tool 消息，也不改
    任何 prompt 指令。

    also_reasoning: 历史里已有的 reasoning_content 也过一遍（客户端可能把
    我们出口移过去的 analysis 文本回传）。
    """
    if not isinstance(messages, list):
        return messages, 0
    out = []
    fixed = 0
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        item = dict(m)
        if item.get("role") == "assistant":
            text = item.get("content")
            if isinstance(text, str) and "<" in text:
                body, think = clean(text)
                if body != text:
                    item["content"] = body
                    fixed += 1
                if think:
                    prev = item.get("reasoning_content") or ""
                    item["reasoning_content"] = (prev + "\n" + think).strip() if prev else think
        if also_reasoning and item.get("role") == "assistant":
            rt = item.get("reasoning_content")
            if isinstance(rt, str) and "<" in rt:
                _body, think = clean(rt)
                # reasoning 里残留的 <summary> 展开成思考的一部分，不搬去正文
                rt2 = "\n".join(x.strip() for x in (think + "\n" + _body).split("\n") if x.strip())
                if rt2 != rt:
                    item["reasoning_content"] = rt2
                    fixed += 1
        out.append(item)
    return out, fixed


class Stripper(object):
    """SSE 增量归一化：`feed(增量)` → (正文增量, 思考增量)。

    流末尾必须再调一次 `feed("", final=True)`，把扣在缓冲里的尾巴放出来。

    keep_summary=True 时用于压缩请求：<summary> 标签原样透传（CC 需要它定位摘要），
    只把 <analysis> 收进思考。
    """

    def __init__(self, keep_summary=False):
        self.buf = ""
        self.in_analysis = False
        self.thoughts = []
        self.keep_summary = bool(keep_summary)
        # 保留 summary 时它就不再是「要剥离的标签」，不用扣尾巴
        self.heads = ("<analysis", "</analysis") if self.keep_summary else _TAG_HEADS

    def _emit(self, text):
        if not text:
            return ""
        return text if self.keep_summary else _strip_summary(text)

    def feed(self, text, final=False):
        if text:
            self.buf += text
        out = []
        while True:
            if self.in_analysis:
                m = _CLOSE.search(self.buf)
                if m:
                    self.thoughts.append(self.buf[:m.start()])
                    self.buf = self.buf[m.end():]
                    self.in_analysis = False
                    continue
                keep = 0 if final else _partial_tail(self.buf, _CLOSE_HEADS)
                cut = len(self.buf) - keep
                if cut > 0:
                    self.thoughts.append(self.buf[:cut])
                    self.buf = self.buf[cut:]
                break

            m = _OPEN.search(self.buf)
            if m is None:
                keep = 0 if final else _partial_tail(self.buf, self.heads)
                head = self.buf[:len(self.buf) - keep] if keep else self.buf
                self.buf = self.buf[len(self.buf) - keep:] if keep else ""
                if head:
                    out.append(self._emit(head))
                break

            head = self.buf[:m.start()]
            if head:
                out.append(self._emit(head))
            self.buf = self.buf[m.end():]
            self.in_analysis = True

        return "".join(out), self._drain()

    def _drain(self):
        if not self.thoughts:
            return ""
        text = "".join(self.thoughts)
        self.thoughts = []
        return text
