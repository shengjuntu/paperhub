"""Text cleaning and instruction-backtranslation rubric shared with the PDF Library pipeline."""

import re

REF_RE = re.compile(r"^(references|bibliography|附录|references\s*$)", re.IGNORECASE)
URL_RE = re.compile(r"\b(https?://\S+|www\.\S+)\b")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
ARXIV_RE = re.compile(r"^\s*(arXiv:\S+\s*\[[^\]]*\]\s*[A-Za-z0-9 ]+\s*\d{4})")
PAGE_RE = re.compile(r"^\s*\d+\s*$")
FN_RE = re.compile(r"[\u2060\ufeff]|[*†‡§¶#\u00a7]{1,}")  # 脚注/上标符号
CITE_RE = re.compile(r"\[\s*\d+(?:\s*[-,]\s*\d+)*\s*\]")  # 数字引用 [1] [2,3]
FIG_RE = re.compile(r"^(figure|fig\.|table)\s*\d+", re.IGNORECASE)  # 图题/表题
TOC_DOT_RE = re.compile(r"(?:[.\u00b7]\s*){3,}\s*\d*\s*$")  # 目录点线(含空格分隔)
INDEX_TERM_RE = re.compile(r"^index\s+terms", re.IGNORECASE)


def clean_line(l):
    l = re.sub(URL_RE, " ", l)
    l = re.sub(EMAIL_RE, " ", l)
    l = re.sub(ARXIV_RE, " ", l)
    l = re.sub(FN_RE, " ", l)
    l = re.sub(CITE_RE, " ", l)
    l = re.sub(r"\s+", " ", l)
    return l.strip()


def is_noise_line(l):
    """判断是否噪声行(脚注作者块/图题/目录/索引词等)"""
    if not l:
        return True
    if FIG_RE.match(l):
        return True
    if TOC_DOT_RE.search(l):
        return True
    if INDEX_TERM_RE.match(l):
        return True
    return bool(re.match(r"^[A-Z][A-Za-z&.,\-\s]{0,60}\d{4}$", l))  # 会议名+年份


BACK_SYS = (
    "You are an expert in machine learning, artificial intelligence and speech/language processing research. "
    "Given a passage from a technical paper, generate EXACTLY ONE instruction that the passage directly and "
    "completely answers. The instruction should be a specific, self-contained question or task a researcher "
    "would ask, and must be answerable entirely from the given passage. "
    "Output only the instruction text, nothing else."
)

CUR_SYS = (
    "Evaluate the quality of the following (instruction, answer) pair on a 5-point scale.\n"
    "CRITICAL: First verify the instruction is FAITHFUL to the answer - any numbers, counts, "
    "enumerations, names, or claims in the instruction MUST be supported by the answer. "
    "If the instruction misstates content (e.g. asks about 'three trends' when the answer lists "
    "four, or asserts a wrong number), score it at most 2.\n"
    "1: answer is incomplete, vague, off-topic, or does not answer the instruction\n"
    "2: answer addresses part of the instruction but is missing key content, is not directly "
    "on-topic, or the instruction misstates the answer's content\n"
    "3: answer is complete and factual but contains noise (headers, footnotes, references, "
    "emails), is poorly organized, or only indirectly addresses the instruction\n"
    "4: answer is complete, self-contained, well-organized, and directly answers a FAITHFUL "
    "instruction; minor noise may remain\n"
    "5: perfect answer: expert-level, fully self-contained, directly and comprehensively answers "
    "a faithful instruction with no noise\n"
    "First give a brief one-sentence reasoning, then on the LAST line write exactly 'Score: <n>'."
)
