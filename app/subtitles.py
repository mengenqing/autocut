"""字幕：把识别结果切成字幕条、提取并高亮关键词、输出 ASS（烧录用）与 SRT。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import jieba
import jieba.analyse
import jieba.posseg

from .asr import Word

PUNCT_END = "。！？!?；;"
STRONG_PUNCT = re.compile(r"[。！？!?；;，,、：:]+$")

# 不上字幕的语气词（独立成词时才去掉，避免误伤"啊"出现在"啊呀"等词中的情况）
FILLERS = {"嗯", "啊", "呃", "唔", "哦", "哎", "噢", "哎哟", "哎呀", "嗯嗯", "啊啊", "呃呃",
           "呵呵", "哈哈", "哈哈哈", "噢噢", "哦哦", "唉", "哎哎", "呃嗯", "嗯啊"}


def is_filler(text: str) -> bool:
    return STRONG_PUNCT.sub("", text).strip() in FILLERS


def split_fillers(words: list, cut_boundaries: list[float] | None = None) -> tuple[list, list]:
    """把语气词从词序列里挑出来：返回 (保留的词, 语气词列表)。

    两类判定：
    1. 文本本身就是语气词（嗯/啊/呃…）
    2. 语音模型常把语气词识别成乱字（"文""恶"）：紧邻剪切点、时长 ≤0.6s 的 1~2 字词，
       且不是常见正常单字词（对/好/是/不…），也视为语气词碎片。
    """
    kept, fillers = [], []
    edges = cut_boundaries or []
    for i, w in enumerate(words):
        if is_filler(w.text):
            fillers.append(w)
            continue
        core = STRONG_PUNCT.sub("", w.text).strip()
        prev_end = words[i - 1].end if i > 0 else -10
        next_start = words[i + 1].start if i + 1 < len(words) else 1e9
        # 必须前后都有明显停顿（或位于开头/结尾），才算孤立的单字碎片
        gap_before = w.start - prev_end if i > 0 else 1.0
        gap_after = next_start - w.end if i + 1 < len(words) else 1.0
        isolated = gap_before >= 0.3 and gap_after >= 0.3
        if (len(core) == 1 and (w.end - w.start) <= 0.5
                and core not in _KEEP_SHORT and isolated):
            fillers.append(w)
            continue
        kept.append(w)
    return kept, fillers


# 常见的正常单字词（虚词/代词/应答词），不当作语气词
_KEEP_SHORT = {"对", "好", "是", "不", "行", "没", "有", "来", "看", "听", "走", "去", "这", "那",
               "我", "你", "他", "她", "它", "谁", "吗", "呢", "吧", "呀", "啦", "哦", "嗯", "啊",
               "了", "的", "地", "得", "着", "过", "和", "与", "或", "把", "被", "在", "就", "都",
               "也", "还", "又", "再", "才", "很", "更", "最", "太", "别", "让", "给", "向", "从",
               "到", "为", "以", "之", "其", "但", "而", "且", "若", "虽", "即", "则", "等", "个",
               "们", "你", "您", "咱", "啥", "咋", "怎", "哪", "嘛", "呗", "哈", "嘿", "喂", "嗨"}


def filler_clusters(fillers: list, min_count: int = 3, min_span: float = 1.0,
                    max_gap: float = 0.8) -> list[tuple[float, float]]:
    """找出"扎堆"的语气词：相邻语气词间隔 < max_gap 视为一簇，簇内 ≥min_count 个或跨度 ≥min_span 秒才剪。"""
    if not fillers:
        return []
    clusters: list[list] = []
    for w in fillers:
        if clusters and w.start - clusters[-1][-1].end < max_gap:
            clusters[-1].append(w)
        else:
            clusters.append([w])
    out = []
    for c in clusters:
        if len(c) >= min_count or (c[-1].end - c[0].start) >= min_span:
            out.append((max(0.0, c[0].start - 0.05), c[-1].end + 0.05))
    return out


@dataclass
class Cue:
    start: float
    end: float
    text: str                      # 纯文本（无标点）
    en: str = ""                   # 英文小字幕（双语风格用，可能为空）
    hl: list[tuple[int, int]] = field(default_factory=list)   # 需高亮的字符区间 [s, e)
    words: list = field(default_factory=list)                 # 组成该条字幕的词（带时间戳）
    standalone: bool = False       # 长停顿包围的独立词组，豁免碎片合并
    breaks: set[int] = field(default_factory=set)             # 条内自然分句位置（字符索引）

    @property
    def plain(self) -> str:
        return self.text.replace("\n", "")


def _fmt_time_ass(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _fmt_time_srt(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    ms = int(round((s - int(s)) * 1000))
    s = int(s)
    if ms == 1000:
        ms, s = 0, s + 1
    return f"{int(h):02d}:{int(m):02d}:{s:02d},{ms:03d}"


# 白名单：字幕只保留汉字、字母、数字，其余任何标点/符号一律去掉
_NON_SUBTITLE_CHARS = re.compile(r"[^一-鿿A-Za-z0-9]+")


def _strip_punct(text: str) -> str:
    return _NON_SUBTITLE_CHARS.sub("", text)


# 断句节奏：先按候选切点做全局评分，再在条内折成最多两行
SOFT_CAP = 10             # 单行理想字数
HARD_CAP_DEFAULT = 16     # 单行硬上限（参考成片每行 4~16 字，可被画面宽度收窄）
MAX_CUE_LINES = 2         # 一个语意条最多两行，避免为了凑短把半句话分两次上屏
MAX_DISPLAY = 6.0         # 异常时间戳导致的超长显示，钳到该秒数
HARD_PAUSE = 0.9          # 词间停顿超过该秒数，视为另起一句的硬边界
PAUSE_BOUNDARY = 0.30     # 约 0.3 秒的可感知停顿，只作为候选切点，不会从词内切开
MIN_CUE_CHARS = 4         # 少于该字数的碎片优先并入同一句的相邻条
CLAUSE_PUNCT = "，,：:"   # 逗号/冒号是候选分句边界；顿号不拆，避免拆开并列词组

# 常见产品/口播术语显式加入词典，避免“口播视频”“画质”“智能剪辑”等被从中间切开
for _term in ("一键剪口播视频", "一键剪口播", "口播视频", "智能剪辑", "一键剪辑", "剪辑工作台", "原视频", "高亮显示",
              "图片素材", "导出画质", "视频变速", "字幕识别", "关键词", "笔记本电脑", "智能剪辑工作台",
              "跳剪", "画质", "口播", "剪映", "豆包", "七十秒", "四十八秒", "十九秒", "两张配图"):
    jieba.add_word(_term, tag="n")

# 字幕条不宜以这些字开头/收尾（虚词边界），用于判断回退断点和悬空成分
BAD_START = set("的了地得着过和与或就都也还但而且把被给向从在以则等个们吗呢吧呀啦")
BAD_END = set("的是了在和与把被就都也还但而给向从为以之其则等吗呢吧")

# 操作演示里的动作词和宾语；“上传……图片素材”即使中间有犹豫，也不能按停顿拆成两条
_ACTION_VERB_RE = re.compile(
    r"(上传|插入|添加|加入|选择|调整|导出|打开|点击|输入|设置|移动|拖动|拖拽|显示|隐藏|"
    r"预览|识别|高亮|配|生成|删除|去掉|剪掉|保留|跳剪|压缩|切换|拉过来|拖进来|剪|加|选|放|搞|搓)"
)
_OBJECT_NOUN_RE = re.compile(
    r"(视频|音频|图片|素材|照片|字幕|关键词|画质|参数|位置|封面|效果|片段|文件|文件夹|"
    r"文案|配音|音乐|标题|比例|速度|模型|工作台|软件|方案|提示词|配图|口播)"
)
_CHANGE_RESULT_RE = re.compile(r"(变成|变为|剪到|剪成|压缩到|减到|剩下|跳剪了?|花了|显示|大概?是)")
_RESULT_NOUN_RE = re.compile(r"^(?:[0-9零一二两三四五六七八九十百千万]+[张个条段次倍]?)?.*(配图|图片|素材|字幕|片段|处|张)")
_TRANSITION_RE = re.compile(
    r"^(然后呢|然后|接下来|下面|再然后|还有就是|还有|另外|比如说|比如|例如|结果是?|最后|"
    r"首先|其次|接着|这时候|你看|你们看|给你们看|看一下|这个是|这边是|这边|这里|这是)"
)
_EXAMPLE_RE = re.compile(r"^(比如说|比如|例如)")
_DEMONSTRATION_RE = re.compile(r"^(这边|这里|这个是|这是).{0,12}(上传|插入|添加|选择|调整|导出|打开|设置|显示|剪|加|选)")
_DISCOURSE_MARKER_RE = re.compile(r"^(然后呢|然后就是|然后|就是说|还有就是|就是|这个|那个|呃|嗯|啊)+$")
_LEADING_FILLER_RE = re.compile(r"^(?:然后呢就是|还有就是|然后就是|然后呢|就是说|就是){1,2}")
_TRAILING_CONNECTIVE_RE = re.compile(r"(?:还有就是|然后就是|就是说|还有|然后|就是)$")
_DEPENDENT_TAIL_RE = re.compile(r"(很多|一些|这个|那个|这些|那些|因为|所以|如果|虽然|但是|而且|然后|就是|的|了|在|把|被)$")
_COMPLETE_PREDICATE_RE = re.compile(
    r"(太|真的|非常|特别|挺|好|最)?[^，。！？]{0,4}"
    r"(麻烦|简单|快|慢|好|难|累|爽|牛|满意|不错|可以|行|多|少|久|清楚|方便)(了|的|吧)?$"
)
_NUMBER_TOKEN = (
    r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万亿]+)"
    r"(?:\s*(?:秒|分钟|分|小时|元|块|张|个|次|倍|条|段|天|年|月|%|％))?"
)
_NUMBER_RANGE_RE = re.compile(
    rf"(?:从|由)?{_NUMBER_TOKEN}\s*(?:到|至|变成|变为|剪到|剪成|压缩到|减到)?\s*{_NUMBER_TOKEN}"
)


def _flatten_chars(words: list) -> list[dict]:
    """展开为字符级序列，同时保留词内/词尾的标点和真实停顿边界。

    标点只用于断句，不进入最终文本。这样云端按完整句返回时，句内逗号也不会丢失。
    """
    flat: list[dict] = []
    pending_hard = False
    pending_soft = False
    for wi, w in enumerate(words):
        gap = (w.start - words[wi - 1].end) if wi > 0 else 0.0
        first_in_word = True
        n = len(_strip_punct(w.text))
        k = 0
        for raw in str(w.text):
            if raw in PUNCT_END:
                pending_hard, pending_soft = True, False
                continue
            if raw in CLAUSE_PUNCT:
                if not pending_hard:
                    pending_soft = True
                continue
            if not re.fullmatch(r"[一-鿿A-Za-z0-9]", raw):
                continue
            if n <= 1:
                cs, ce = w.start, w.end
            else:
                cs = w.start + (w.end - w.start) * k / n
                ce = w.start + (w.end - w.start) * (k + 1) / n
            hard = pending_hard or (first_in_word and gap >= HARD_PAUSE)
            soft = pending_soft or (first_in_word and gap >= PAUSE_BOUNDARY)
            flat.append({"ch": raw, "s": cs, "e": ce, "src": w,
                         "hard_p": hard, "soft_p": soft and not hard, "jieba": False})
            pending_hard = pending_soft = False
            first_in_word = False
            k += 1
    return flat


def _mark_jieba(seg: list[dict]) -> None:
    """标注整段文本的语言词边界，所有断点都只能落在这些位置上。"""
    cut_pos: set[int] = set()
    pos = 0
    for tok in jieba.lcut("".join(x["ch"] for x in seg)):
        pos += len(tok)
        cut_pos.add(pos)
    for i, x in enumerate(seg):
        x["jieba"] = i in cut_pos


def _pos_maps(plain: str) -> tuple[dict[int, str], dict[int, str], dict[int, str], dict[int, str]]:
    """返回字符边界处左右词的词性和原词。"""
    left_flag: dict[int, str] = {}
    right_flag: dict[int, str] = {}
    left_word: dict[int, str] = {}
    right_word: dict[int, str] = {}
    pos = 0
    for tok in jieba.posseg.cut(plain):
        start = pos
        pos += len(tok.word)
        left_flag[pos] = tok.flag
        left_word[pos] = tok.word
        right_flag[start] = tok.flag
        right_word[start] = tok.word
    return left_flag, right_flag, left_word, right_word


def _protected_positions(plain: str) -> set[int]:
    """数字单位、数值变化区间内部不允许切；边界位置本身不保护。"""
    protected: set[int] = set()
    patterns = [_NUMBER_RANGE_RE, re.compile(_NUMBER_TOKEN)]
    for pattern in patterns:
        for m in pattern.finditer(plain):
            for p in range(m.start() + 1, m.end()):
                protected.add(p)
    return protected


def _is_complete_short(text: str) -> bool:
    if len(text) < 4:
        return False
    suffix = text[-8:]
    if _COMPLETE_PREDICATE_RE.search(suffix):
        return True
    # “看效果吧 / 剪完了”这类动宾/结果短句也可以独立显示。
    return bool(_ACTION_VERB_RE.search(suffix) and re.search(r"(完|好|行|可以|吧|了)$", suffix))


def _has_predicate(text: str) -> bool:
    if _ACTION_VERB_RE.search(text):
        return True
    return bool(re.search(r"(是|有|跑|变|变成|觉得|知道|希望|喜欢|讨厌|满意)", text))


def _is_tight_verb_object(left: str, right: str) -> bool:
    """识别“上传……图片素材”这类紧邻动宾；跨小句的动词和宾语不算。"""
    left_tail = left[-12:]
    if not re.search(
        r"(上传|插入|添加|加入|选择|调整|导出|打开|点击|输入|设置|移动|拖动|拖拽|"
        r"显示|预览|识别|高亮|生成|删除|去掉|剪掉|保留|跳剪|压缩|切换|剪|加|选|放)$",
        left_tail,
    ):
        return False
    if _TRANSITION_RE.match(right) or _DEMONSTRATION_RE.match(right):
        return False
    head = right[:10]
    head = re.sub(r"^(这个|那个|这些|那些|一?些|一张|一个|两张|两个|几张)+", "", head)
    return bool(_OBJECT_NOUN_RE.search(head[:8]))


def _boundary_kinds(seg: list[dict]) -> dict[int, str]:
    """给每个候选切点分类：独立操作、举例、结果、普通停顿、词边界或禁止拆开。"""
    plain = "".join(x["ch"] for x in seg)
    protected = _protected_positions(plain)
    left_flag, right_flag, left_word, right_word = _pos_maps(plain)
    kinds: dict[int, str] = {}

    for j in range(1, len(plain)):
        left = plain[max(0, j - 14):j]
        right = plain[j:j + 16]
        strong = bool(j < len(seg) and (seg[j].get("soft_p") or seg[j].get("hard_p")))
        # _mark_jieba 把“边界 j”标在边界后的第 j 个字符上，因此这里看 seg[j]。
        word_end = bool(j < len(plain) and seg[j].get("jieba"))

        if j in protected:
            kinds[j] = "protected"
            continue
        if _is_tight_verb_object(left, right):
            kinds[j] = "tight"
            continue

        if _EXAMPLE_RE.match(right):
            kinds[j] = "example"
        elif _DEMONSTRATION_RE.match(right):
            kinds[j] = "action"
        elif strong and _is_complete_short(left) and len(right) >= 3:
            kinds[j] = "action"
        elif strong and _ACTION_VERB_RE.search(left) and (
                _has_predicate(right) or _RESULT_NOUN_RE.match(right)):
            kinds[j] = "action"
        elif strong and _CHANGE_RESULT_RE.search(left[-8:]) and _RESULT_NOUN_RE.match(right):
            kinds[j] = "result"
        elif strong and len(left) >= 5 and len(right) >= 4 and (
                _has_predicate(left) or _has_predicate(right)):
            # 两个相对完整的小句，逗号/停顿已经给出换条优先级。
            kinds[j] = "action"
        elif _TRANSITION_RE.match(right) and (strong or word_end):
            kinds[j] = "transition"
        elif strong:
            kinds[j] = "soft"
        elif word_end:
            # 数字/量词、动词/宾语、指代/程度/修饰词与中心语等紧邻成分不按字幕条拆开。
            lf, rf = left_flag.get(j, ""), right_flag.get(j, "")
            rw = right_word.get(j, "")
            if lf == "m" and (rf.startswith("q") or rw in {"秒", "张", "个", "次"}):
                kinds[j] = "tight"
            elif lf in ("v", "vn") and (rf.startswith("n") or rf.startswith("q")):
                kinds[j] = "tight"
            elif lf in ("r", "d", "a") and rf in ("v", "vn", "a", "d"):
                kinds[j] = "tight"
            elif lf in ("a", "m", "q", "r", "d") and rf.startswith(("n", "v", "a")):
                kinds[j] = "tight"
            elif rf.startswith("v") and rw in {"是", "有", "在"} and (
                    lf.startswith("n") or lf == "r"):
                kinds[j] = "tight"
            else:
                kinds[j] = "word"
        else:
            kinds[j] = "inside_word"
    return kinds


_CUT_REWARD = {
    "action": 3.2,
    "result": 3.0,
    "example": 2.8,
    "transition": 1.5,
    "soft": 0.75,
    "word": 0.05,
}
_MISSED_BOUNDARY_PENALTY = {
    "action": 2.6,
    "result": 2.4,
    "example": 2.2,
    "transition": 1.0,
    "soft": 0.18,
}
_FORBIDDEN_CUTS = {"protected", "tight", "inside_word"}


def _segment_score(seg: list[dict], start: int, end: int, line_cap: int,
                   max_total: int, kinds: dict[int, str]) -> float:
    """评估一个候选字幕条：意思完整、读得完、长度协调，而不是只看字数。"""
    part = seg[start:end]
    text = "".join(x["ch"] for x in part)
    length = len(text)
    duration = max(0.05, part[-1]["e"] - part[0]["s"])

    # 固定换条成本 + 长度软评分。长度按“行容量”评估：一个意思超过一行时允许折两行，
    # 不能仅因为总字数超过 16 就把连贯动作拆成多个字幕条。
    score = -0.70
    if length <= line_cap:
        score += 0.72 - 0.018 * abs(length - 11)
    elif length <= max_total:
        # 同一意思需要两行时，不应比拆成两条完整短句差太多。
        score += 0.82 - 0.012 * (length - line_cap)
    else:
        score -= 3.0

    if length < MIN_CUE_CHARS:
        score -= 2.2
        if _DISCOURSE_MARKER_RE.fullmatch(text):
            score -= 4.0
    elif _DISCOURSE_MARKER_RE.fullmatch(text):
        score -= 4.5

    # 读不完 / 显示太久：时间戳异常时只做软惩罚，最终时长还会钳制。
    if length >= 5 and duration < length * 0.10:
        score -= 1.4
    if duration > 7.0 and length <= line_cap:
        score -= 0.7

    complete = _is_complete_short(text)
    if start > 0 and not seg[start].get("soft_p") and text[0] in BAD_START:
        score -= 0.55
    if text[-1] in BAD_END and not complete:
        score -= 1.25
    if length >= 3 and _DEPENDENT_TAIL_RE.search(text) and not complete:
        score -= 1.1

    # 该拆开的独立动作/举例/结果没有拆，合并时扣分。
    for j in range(start + 1, end):
        score -= _MISSED_BOUNDARY_PENALTY.get(kinds.get(j, ""), 0.0)

    if end < len(seg):
        score += _CUT_REWARD.get(kinds.get(end, ""), 0.0)
    else:
        score += 0.8
    return score


def _segment_flat(seg: list[dict], line_cap: int) -> list[list[dict]]:
    """在候选切点中做全局最优分段，避免第一条整齐、下一条只剩半句话。"""
    if not seg:
        return []
    _mark_jieba(seg)
    max_total = line_cap * MAX_CUE_LINES

    # DP 只在两行容量内枚举起点；中文分词和标点通常已提供足够切点。
    # 若极端长句没有合法路径，再在 DP 失败后按容量安全硬切。
    chunks = [seg]
    groups: list[list[dict]] = []

    for chunk in chunks:
        n = len(chunk)
        if n == 0:
            continue
        kinds = _boundary_kinds(chunk)
        cuttable = {0, n}
        for j, kind in kinds.items():
            if kind not in _FORBIDDEN_CUTS:
                cuttable.add(j)

        neg_inf = float("-inf")
        dp = [neg_inf] * (n + 1)
        parent = [-1] * (n + 1)
        dp[0] = 0.0

        for end in range(1, n + 1):
            if end < n and end not in cuttable:
                continue
            lo = max(0, end - max_total)
            for start in range(lo, end):
                if start != 0 and start not in cuttable:
                    continue
                if end - start > max_total:
                    continue
                cand = dp[start] + _segment_score(chunk, start, end, line_cap, max_total, kinds)
                if cand > dp[end]:
                    dp[end] = cand
                    parent[end] = start

        if dp[n] == neg_inf:
            # 极端分词/时间戳异常时的安全回退：按容量硬切，保证有输出。
            start = 0
            while start < n:
                groups.append(chunk[start:start + max_total])
                start += max_total
            continue

        bounds: list[tuple[int, int]] = []
        end = n
        while end > 0:
            start = parent[end]
            if start < 0:
                start = max(0, end - max_total)
            bounds.append((start, end))
            end = start
        for start, end in reversed(bounds):
            if end > start:
                groups.append(chunk[start:end])

    return groups


def _new_cue(group: list[dict]) -> Cue:
    words = [Word(x["s"], x["e"], x["ch"]) for x in group]
    breaks = {i for i in range(1, len(group)) if group[i]["soft_p"]}
    return Cue(group[0]["s"], group[-1]["e"], "".join(x["ch"] for x in group),
               words=words, breaks=breaks)


def _trim_leading_filler(cue: Cue) -> None:
    """去掉条首无信息的“然后呢/就是/还有就是”，时间轴从保留的第一个字开始。"""
    text = cue.plain
    m = _LEADING_FILLER_RE.match(text)
    if not m or len(text) - m.end() < 5 or len(cue.words) < len(text):
        return
    n = m.end()
    cue.words = cue.words[n:]
    cue.start = cue.words[0].start
    cue.breaks = {p - n for p in cue.breaks if p > n}
    cue.text = "".join(w.text for w in cue.words)


def _move_trailing_connectives(cues: list[Cue]) -> None:
    """把上一条末尾的“还有就是/然后”等连接词移到下一条，避免悬在句尾。"""
    for i in range(len(cues) - 1):
        cur, nxt = cues[i], cues[i + 1]
        text = cur.plain
        m = _TRAILING_CONNECTIVE_RE.search(text)
        if not m or m.start() < 4 or len(cur.words) < len(text):
            continue
        cut = m.start()
        moved = cur.words[cut:]
        if not moved or len(nxt.plain) + len(moved) > HARD_CAP_DEFAULT * MAX_CUE_LINES:
            continue
        cur.words = cur.words[:cut]
        cur.end = cur.words[-1].end
        cur.text = "".join(w.text for w in cur.words)
        nxt.words = moved + nxt.words
        nxt.start = moved[0].start
        nxt.breaks = {p + len(moved) for p in nxt.breaks}
        nxt.text = "".join(w.text for w in nxt.words)


def _split_long_atom(atom: list[dict], max_total: int) -> list[list[dict]]:
    """单个分句超过两行时，只在词边界拆成多个完整词组，优先靠近自然停顿。"""
    if len(atom) <= max_total:
        return [atom]
    _mark_jieba(atom)
    out: list[list[dict]] = []
    start = 0
    while start < len(atom):
        remain = len(atom) - start
        if remain <= max_total:
            out.append(atom[start:])
            break
        lo = start + max(8, max_total // 2)
        hi = min(len(atom) - 1, start + max_total)
        candidates = [p for p in range(lo, hi + 1)
                      if atom[p]["jieba"] and atom[p]["ch"] not in BAD_START
                      and atom[p - 1]["ch"] not in BAD_END]
        if not candidates:
            candidates = [p for p in range(start + 2, hi + 1) if atom[p]["jieba"]]
        if not candidates:
            candidates = [hi]
        target = start + max_total - 2
        pick = min(candidates, key=lambda p: (
            0 if atom[p]["soft_p"] else 1,
            abs(p - target),
            10 if atom[p]["ch"] in BAD_START or atom[p - 1]["ch"] in BAD_END else 0,
        ))
        out.append(atom[start:pick])
        start = pick
    return out


def _best_line_break(cue: Cue, line_cap: int) -> int | None:
    """单行放得下就不折；需要两行时在自然词组边界选择最协调的折行点。"""
    chars = cue.words
    n = len(chars)
    if n <= line_cap or n < 2:
        return None

    plain = "".join(w.text for w in chars)
    left_flags, right_flags, left_words, right_words = _pos_maps(plain)
    cut_pos = set(left_words)
    protected = _protected_positions(plain)
    units = {"秒", "分钟", "小时", "个", "张", "次", "年", "月", "日", "倍", "条", "段"}

    lo = max(1, n - line_cap)
    hi = min(n - 1, line_cap)
    natural = [p for p in cue.breaks if lo <= p <= hi and p not in protected]
    word_cuts = [p for p in range(lo, hi + 1) if p in cut_pos and p not in protected]
    candidates = natural or word_cuts or [p for p in range(lo, hi + 1) if p not in protected]
    if not candidates:
        candidates = list(range(lo, hi + 1))
    if not candidates:
        return None

    def score(p: int) -> tuple:
        left_flag = left_flags.get(p, "")
        right_flag = right_flags.get(p, "")
        bad = 0.0
        if p in cue.breaks:
            bad -= 2.0
        bad += int(chars[p - 1].text in BAD_END) * 1.0
        bad += int(chars[p].text in BAD_START) * 3.5

        # 动宾、程度词+动作、主谓、数量单位和连接成分尽量不拆。
        if left_flag in ("v", "vn") and right_flag.startswith("n"):
            bad += 3.0
        if left_flag in ("d", "a") and right_flag in ("v", "vn", "a"):
            bad += 4.0
        if left_flag == "r" and right_flag in ("v", "vn", "a", "d"):
            bad += 3.5
        if left_flag.startswith("n") and right_flag in ("v", "vn"):
            bad += 2.0
        if left_words.get(p) in ("一键", "一键式", "从", "由"):
            bad += 2.5
        if left_words.get(p) in ("因为", "所以", "如果", "虽然", "但是", "而且", "然后", "就是"):
            bad += 2.2
        if left_flag == "m" and (right_flag in ("m", "q") or right_words.get(p) in units):
            bad += 3.0
        if left_words.get(p) == "一" or right_words.get(p) in units:
            bad += 1.5
        if _is_tight_verb_object(plain[max(0, p - 10):p], plain[p:p + 10]):
            bad += 3.5

        # 两行长度接近是次级目标，保住词组优先。
        balance = abs(p - (n - p))
        return (bad, balance, p)

    return min(candidates, key=score)


def _reflow_cue(cue: Cue, line_cap: int) -> None:
    """单行放得下就单行，否则在自然词组边界折成两行。"""
    plain = "".join(w.text for w in cue.words) if cue.words else cue.text.replace("\n", "")
    cue.text = plain
    p = _best_line_break(cue, line_cap)
    if p is not None:
        cue.text = plain[:p] + "\n" + plain[p:]


# 识别结果里的重复幻觉：一个词内部整段重复（"X X"），或相邻两个词文本完全相同
_REPEAT_INSIDE = re.compile(r"^(.{2,}?)\1+$")


def _collapse_repeats(words: list) -> list:
    """折叠重复内容，同时保留原识别结果里的标点供断句使用。"""
    out: list = []
    for w in words:
        original = str(w.text).strip()
        t = _strip_punct(original)
        m = _REPEAT_INSIDE.match(t)
        if m:
            unit = m.group(1)
            trailing = original[-1] if original and original[-1] in PUNCT_END + CLAUSE_PUNCT else ""
            original = unit + trailing
            t = unit
        if out and t == _strip_punct(out[-1].text) and (w.start - out[-1].end) < 0.3:
            out[-1] = Word(out[-1].start, max(out[-1].end, w.end), out[-1].text)
            continue
        out.append(Word(w.start, w.end, original))
    return out


def build_cues(words: list[Word], max_chars: int = HARD_CAP_DEFAULT) -> list[Cue]:
    """按“一个动作/判断/结果”选择字幕条，再处理两行排版和时间。

    句末标点和长停顿先形成不可跨越的句子；句内把逗号、约 0.3 秒停顿、转折/举例/
    操作切换和词边界作为候选切点，由全局评分选择整段最优切法。最终文本不带标点。
    """
    if not words:
        return []
    line_cap = max(6, min(max_chars, HARD_CAP_DEFAULT))
    max_total = line_cap * MAX_CUE_LINES
    flat = _flatten_chars(_collapse_repeats(words))

    sentences: list[list[dict]] = []
    cur: list[dict] = []
    for f in flat:
        if cur and f["hard_p"]:
            sentences.append(cur)
            cur = []
        cur.append(f)
    if cur:
        sentences.append(cur)

    raw_groups: list[list[dict]] = []
    for sentence in sentences:
        raw_groups.extend(_segment_flat(sentence, line_cap))

    cues = [_new_cue(g) for g in raw_groups if g]
    for cue in cues:
        if len(cue.plain) <= 12 and _is_complete_short(cue.plain):
            cue.standalone = True
    _merge_fragments(cues, max_total)
    _move_trailing_connectives(cues)
    for cue in cues:
        _trim_leading_filler(cue)
        _reflow_cue(cue, line_cap)
    _fix_durations(cues)
    return cues


def _merge_fragments(cues: list[Cue], max_total: int = HARD_CAP_DEFAULT * MAX_CUE_LINES) -> None:
    """把过短碎片并入相邻语意条，但绝不为了合并而突破两行容量。"""
    again = True
    while again and len(cues) > 1:
        again = False
        for i, c in enumerate(cues):
            marker_only = bool(_DISCOURSE_MARKER_RE.fullmatch(c.plain))
            if c.standalone or (len(c.plain) >= MIN_CUE_CHARS and not marker_only):
                continue
            prev_gap = c.start - cues[i - 1].end if i > 0 else 1e9
            next_gap = cues[i + 1].start - c.end if i + 1 < len(cues) else 1e9
            if len(c.plain) >= 2 and prev_gap >= HARD_PAUSE and next_gap >= HARD_PAUSE:
                if c.plain[0] not in BAD_START and c.plain[-1] not in BAD_END:
                    c.standalone = True
                    continue
            choices = []
            for j in (i - 1, i + 1):
                if (0 <= j < len(cues) and not cues[j].standalone
                        and len(cues[j].plain) + len(c.plain) <= max_total):
                    gap = prev_gap if j < i else next_gap
                    side_pref = 0 if marker_only and j > i else 1
                    choices.append((side_pref, gap >= HARD_PAUSE, len(cues[j].plain), j))
            if not choices:
                continue
            j = min(choices)[-1]
            tgt = cues[j]
            if j < i:
                offset = len(tgt.words)
                tgt.breaks |= {p + offset for p in c.breaks}
                combined = tgt.words + c.words
            else:
                tgt.breaks = set(c.breaks) | {p + len(c.words) for p in tgt.breaks}
                combined = c.words + tgt.words
            combined.sort(key=lambda x: x.start)
            tgt.words = combined
            tgt.start, tgt.end = combined[0].start, combined[-1].end
            tgt.text = "".join(x.text for x in combined)
            cues.pop(i)
            again = True
            break


def _fix_durations(cues: list[Cue]) -> None:
    """按逐词时间戳保证可读时长，句尾留一点余量，且不与下一条重叠。"""
    for i, c in enumerate(cues):
        nxt_start = cues[i + 1].start if i + 1 < len(cues) else c.end + 1.0
        speech_end = c.words[-1].end if c.words else c.end
        # 有空间时短句显示约 0.85 秒，句尾再多留 0.1 秒；下一条紧贴时不抢时间。
        target_end = max(c.end, speech_end + 0.10)
        available = max(0.0, nxt_start - c.start - 0.03)
        min_hold = min(0.85, max(0.45, available))
        target_end = max(target_end, c.start + min_hold)
        upper = min(nxt_start - 0.03, c.start + MAX_DISPLAY)
        c.end = min(target_end, upper)
        if c.end <= c.start:
            c.end = min(c.start + 0.5, max(c.start + 0.1, upper))


def enforce_caps(cues: list[Cue], max_chars: int = HARD_CAP_DEFAULT) -> list[Cue]:
    """大模型纠错后的统一兜底：去标点、两行容量拆短、自然折行。"""
    line_cap = max(6, min(max_chars, HARD_CAP_DEFAULT))
    max_total = line_cap * MAX_CUE_LINES
    out: list[Cue] = []
    for cue in cues:
        text = _strip_punct(cue.text)
        if not text:
            continue
        old = "".join(w.text for w in cue.words)
        if old == text:
            seg = [{"ch": w.text, "s": w.start, "e": w.end, "src": w,
                    "hard_p": False, "soft_p": i in cue.breaks, "jieba": False}
                   for i, w in enumerate(cue.words)]
        else:
            n = len(text)
            s0, e0 = cue.start, max(cue.end, cue.start + 0.1)
            seg = [{"ch": ch, "s": s0 + (e0 - s0) * k / n,
                    "e": s0 + (e0 - s0) * (k + 1) / n, "src": None,
                    "hard_p": False, "soft_p": False, "jieba": False}
                   for k, ch in enumerate(text)]
        for grp in _segment_flat(seg, line_cap):
            cue = _new_cue(grp)
            if len(cue.plain) <= 12 and _is_complete_short(cue.plain):
                cue.standalone = True
            out.append(cue)
    _merge_fragments(out, max_total)
    _move_trailing_connectives(out)
    for cue in out:
        _trim_leading_filler(cue)
        _reflow_cue(cue, line_cap)
    _fix_durations(out)
    return out


_STOPWORDS = {
    "自己", "我们", "你们", "他们", "她们", "大家", "一个", "一些", "没有", "就是", "什么", "这个", "那个",
    "可以", "不是", "觉得", "事情", "问题", "东西", "时间", "今天", "所以", "但是", "因为", "如果", "已经",
    "还是", "以及", "然后", "可能", "发现", "一样", "真的", "其实", "非常", "很多", "特别", "时候", "地方",
    "别人", "一个人", "一点", "所有", "这些", "那些", "这样", "那样", "如何", "为什么", "起来", "出来",
    "过来", "下去", "知道", "认为", "希望", "需要", "应该", "开始", "继续", "成为", "变得",
    # 高频但低信息量的口播词/泛化词，不应为了多几条高亮而入选
    "这边", "那里", "一下", "总共", "最最", "比如说", "还有", "不用", "满意", "要求", "上传",
    "调整", "放大", "效果", "视频", "空白", "十九", "十八", "二十", "看看", "看一下", "就是",
    "一键", "智能", "收费", "预览", "太牛", "素材", "软件", "剪口", "小时", "内容", "感觉",
    "追求", "读完", "只读", "停下来", "区别", "分享", "看起来", "有没有", "拿到", "不妨", "启发",
    "一键剪口", "才能", "好像", "观察", "留下", "拼命",
}


def extract_keywords(text: str, top_k: int = 12) -> list[str]:
    """按 TF-IDF/TextRank 综合排名，再用词性过滤普通动词、虚词和低信息词。"""
    text = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", " ", text)
    if not text.strip():
        return []
    flags = {w.word: w.flag for w in jieba.posseg.cut(text)}
    scores: dict[str, float] = {}
    candidate_count = max(30, top_k * 3)
    for fn in (jieba.analyse.extract_tags, jieba.analyse.textrank):
        try:
            ranked = fn(text, topK=candidate_count, withWeight=True)
        except Exception:
            continue
        for rank, item in enumerate(ranked):
            k = str(item[0]).strip()
            scores[k] = scores.get(k, 0.0) + (candidate_count - rank) / candidate_count

    # 召回“假努力/真积累/知识卡片”这类分词器默认不作为一个词的主题短语。
    # 只在同一句内组合，且组成词有排名或组合本身重复出现，避免随意拼接。
    tokens = list(jieba.posseg.cut(text))
    prev = None
    for tok in tokens:
        if not tok.word.strip():
            prev = None
            continue
        if prev is not None:
            compound = prev.word + tok.word
            modifier = prev.word in {"假", "真", "新", "旧", "大", "小", "高", "低", "长", "短", "好", "坏"}
            noun_pair = ((prev.flag.startswith("n") or prev.word == "知识")
                         and tok.flag in ("n", "nz", "vn")
                         and tok.word not in {"假", "真", "新", "旧"})
            if 3 <= len(compound) <= 6 and ((modifier and tok.flag in ("n", "v", "vn", "ad", "a")) or noun_pair):
                component_score = scores.get(prev.word, 0.0) + scores.get(tok.word, 0.0)
                freq = text.count(compound)
                if component_score > 0 or freq >= 2:
                    scores[compound] = max(scores.get(compound, 0.0),
                                           component_score + 0.8 + min(freq, 3) * 0.15)
                    flags[compound] = "nz"
        prev = tok

    allowed = []
    for k, score in scores.items():
        flag = flags.get(k, "")
        informative_pos = (flag.startswith("n") or flag in ("vn", "v", "ad", "eng") or k.isascii())
        if (2 <= len(k) <= 6 and k not in _STOPWORDS and not k.isdigit()
                and informative_pos):
            allowed.append((score, len(k), k))
    allowed.sort(reverse=True)
    return [k for _, _, k in allowed[:top_k]]


def mark_highlights(cues: list[Cue], keywords: list[str], extra: list[str],
                    max_per_line: int = 2) -> None:
    """在每条字幕里标记要高亮的关键词区间。extra 优先且始终高亮。"""
    extra = [k for k in dict.fromkeys(extra) if len(k) >= 1]
    pool = extra + [k for k in keywords if k not in extra]
    # 长词优先匹配，避免"延迟满足"被"满足"抢先
    pool.sort(key=len, reverse=True)
    for c in cues:
        spans: list[tuple[int, int]] = []
        taken: list[tuple[int, int]] = []
        for k in pool:
            if len(spans) >= max_per_line:
                break
            pos = 0
            while True:
                idx = c.text.find(k, pos)
                if idx < 0:
                    break
                span = (idx, idx + len(k))
                pos = idx + len(k)
                if any(not (span[1] <= t[0] or span[0] >= t[1]) for t in taken):
                    continue
                spans.append(span)
                taken.append(span)
                if len(spans) >= max_per_line:
                    break
        spans.sort()
        c.hl = spans


def _ass_escape(text: str) -> str:
    return text.replace("{", "(").replace("}", ")").replace("\n", "\\N")


def to_ass(cues: list[Cue], width: int, height: int, font_size: int = 60,
           position_pct: float = 9.0, highlight_scale: int = 112,
           font: str = "Microsoft YaHei", bold: bool = False, outline_scale: float = 3.0,
           bilingual: bool = False, en_font_size: int = 40, en_font: str = "",
           hl_color: str = "&H0000FFFF&", shadow: float = 0.0, spacing: float = 0.0) -> str:
    """生成 ASS。font_size / en_font_size / outline_scale / shadow 都以 1080 短边为基准自动缩放。"""
    short = min(width, height)
    scale = short / 1080
    size = max(24, round(font_size * scale))
    en_size = max(14, round(en_font_size * scale))
    outline = max(1, round(outline_scale * scale))
    shadow_px = max(0, round(shadow * scale))
    spacing_px = round(spacing * scale, 1)
    bold_flag = 1 if bold else 0
    # position_pct 是“距底部高度占画面的百分比”（0~60），不是 0~1 的小数
    pos = max(0.0, min(60.0, float(position_pct)))
    margin_v = round(height * pos / 100)
    margin_h = round(width * 0.04)
    hl_open = "{\\c%s\\b1\\fscx%d\\fscy%d}" % (hl_color, highlight_scale, highlight_scale)
    hl_close = "{\\c&H00FFFFFF&\\b%d\\fscx100\\fscy100}" % bold_flag
    # 双语时英文单独一条事件、单独样式：字号更小、描边更细，能压在中文字幕正下方
    en_outline = max(1, round(outline * 0.55))
    en_gap = round(en_size * 0.16)
    en_margin_v = margin_v
    cn_margin_v = margin_v + round(en_size * 1.2) + en_gap if bilingual else margin_v
    en_style = ""
    if bilingual:
        en_style = (f"Style: En,{en_font or font},{en_size},&H00FFFFFF,&H000000FF,&H00000000,&H96000000,"
                    f"0,0,0,0,100,100,0,0,1,{en_outline},0,2,{margin_h},{margin_h},{en_margin_v},1\n")
    header = f"""[Script Info]
Title: AutoCut Subtitles
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{size},&H00FFFFFF,&H000000FF,&H00000000,&H96000000,{bold_flag},0,0,0,100,100,{spacing_px:g},0,1,{outline},{shadow_px},2,{margin_h},{margin_h},{cn_margin_v},1
{en_style}
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for c in cues:
        text = _ass_escape(c.text)
        if c.hl:
            parts = []
            idx = 0
            for s, e in c.hl:
                parts.append(_ass_escape(c.text[idx:s]))
                parts.append(hl_open + _ass_escape(c.text[s:e]) + hl_close)
                idx = e
            parts.append(_ass_escape(c.text[idx:]))
            text = "".join(parts)
        lines.append(f"Dialogue: 0,{_fmt_time_ass(c.start)},{_fmt_time_ass(c.end)},Default,,0,0,0,,{text}")
        if bilingual and c.en:
            lines.append(f"Dialogue: 1,{_fmt_time_ass(c.start)},{_fmt_time_ass(c.end)},En,,0,0,0,,{_ass_escape(c.en)}")
    return header + "\n".join(lines) + "\n"


def to_srt(cues: list[Cue]) -> str:
    out = []
    for i, c in enumerate(cues, 1):
        out.append(f"{i}\n{_fmt_time_srt(c.start)} --> {_fmt_time_srt(c.end)}\n{c.text}\n")
    return "\n".join(out)


def split_keywords(raw: str) -> list[str]:
    return [k.strip() for k in re.split(r"[,，、\s]+", raw or "") if k.strip()]
