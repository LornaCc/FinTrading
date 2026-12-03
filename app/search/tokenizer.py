"""面向中文（及拉丁文）的轻量分词：CJK 连续段切为重叠二元组，拉丁/数字保留整词。

实现说明（同步写入 README）：
- 这是为了让 SQLite FTS5（unicode61 分词器不认识中文）能对中文做“子串级”匹配：
  索引时把每个 CJK 连续段展开成重叠 bigram（如“云计算”→ 云计 计算），查询词同样处理。
- 因此能命中包含相同二字串的文档，召回近似子串匹配；不支持同义词、语义或词性。
- 拉丁与数字连续段保留为整词并在查询端加前缀 `*`。
"""
import re

_CJK_RANGES = (
    (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF),
    (0x3040, 0x30FF),  # 日文假名（材料中常见）
    (0xAC00, 0xD7AF),  # 韩文音节
)

_IDENT_RE = re.compile(r"[0-9A-Za-z_]")
MAX_QUERY_TOKENS = 24


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _CJK_RANGES)


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    cjk_run: list[str] = []
    latin_run: list[str] = []

    def flush_cjk() -> None:
        if not cjk_run:
            return
        if len(cjk_run) == 1:
            tokens.append(cjk_run[0])
        else:
            s = "".join(cjk_run)
            tokens.extend(s[i:i + 2] for i in range(len(s) - 1))
        cjk_run.clear()

    def flush_latin() -> None:
        if latin_run:
            tokens.append("".join(latin_run).lower())
            latin_run.clear()

    for ch in text:
        if _is_cjk(ch):
            flush_latin()
            cjk_run.append(ch)
        elif _IDENT_RE.match(ch):
            flush_cjk()
            latin_run.append(ch)
        else:
            flush_cjk()
            flush_latin()
    flush_cjk()
    flush_latin()
    return tokens


def build_match_query(query: str) -> str | None:
    """把自然语言查询转成 FTS5 MATCH 表达式（token 之间 AND）；无有效 token 返回 None。

    每个 token 做引号包裹，防止把用户输入当 FTS 语法注入。
    """
    tokens = tokenize(query)[:MAX_QUERY_TOKENS]
    if not tokens:
        return None
    parts = []
    for tok in tokens:
        if all(_IDENT_RE.match(c) for c in tok):
            parts.append(f'"{tok}"*')  # 拉丁/数字：前缀匹配
        else:
            parts.append(f'"{tok}"')
    return " ".join(parts)
