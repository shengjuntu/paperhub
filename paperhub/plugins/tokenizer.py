# -*- coding: utf-8 -*-
"""
tokenizer.py - 中英混合分词器
- 英文: 正则抽取单词，小写化，去停用词
- 中文: 抽取 CJK 连续段，用 jieba 分词，保留长度>=2 的词
"""
import re
import jieba

EN_WORD_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9\-']*[a-zA-Z0-9]")
CJK_RE = re.compile(r'[\u4e00-\u9fff]+')

EN_STOP = set("""the a an and or of to in for on with by as at from is are was were be been being it its
this that these those we our us you your they their them he she his her which who whom whose what when where
why how not no nor but if then than so such only very much many more most some any each every both all other
others do does did done have has had having can could will would should may might must shall about above after
before between during among across into out up down over under again further once here there also because just
even still yet while although though too off well get got make made see seen show shown give given take taken
use used using based base result results show shows figure fig table et al ref doi page pages pp vol no
https http www com org arxiv submitted received accepted published proceedings vol pp edition""".split())

CLUSTER_STOP = EN_STOP | set("""abstract introduction conclusion method methods methodology experiment
experiments experimental dataset datasets data model models modeling modelling framework approach approaches
propose proposed proposes performance results result show shows shown demonstrate demonstrates demonstrates
achieve achieves achieved outperform outperforms outperformed compared comparison baseline baselines state
states paper papers work works task tasks problem problems train trained training test tested testing
validate validation evaluation evaluated evaluate evaluation metrics metric accuracy error errors loss
learning learned learn network networks neural feature features representation representations parameters
parameter encoder decoders token tokens attention transformer layer layers output outputs input inputs
sequence sequences graph graphs image images text texts word words document documents corpus corpora
different various following shown figure figures table tables fig figs section sections reference references
etc e_g i_e eg ie respectively however furthermore moreover additionally overall given obtained obtain obtains
based various""".split())

CJK_STOP = set("的了是在我有和就不人都一个上也很到说要你会着没有看好自己这那什么这个那个我们你们他们因为所以但是如果然后现在时候可以觉得知道还是而且并且或者以及不是就是对关于通过进行作为能够已经这些那些其中应该可能")


def _en_tokens(text):
    return EN_WORD_RE.findall(text)


def _cjk_tokens(text):
    out = []
    for run in CJK_RE.findall(text):
        if len(run) < 2:
            continue
        for t in jieba.lcut(run):
            t = t.strip()
            if len(t) >= 2 and t not in CJK_STOP:
                out.append(t)
    return out


def tokenize(text, aggressive=False):
    if not text:
        return []
    lower = text.lower()
    toks = [t.lower() for t in EN_WORD_RE.findall(lower)]
    if aggressive:
        stop = CLUSTER_STOP
        toks = [t for t in toks if t not in stop and len(t) > 1]
    else:
        toks = [t for t in toks if t not in EN_STOP and len(t) > 1]
    return toks + _cjk_tokens(text)


def tokenize_stream(text, aggressive=False):
    if not text:
        return
    lower = text.lower()
    for t in EN_WORD_RE.findall(lower):
        t = t.lower()
        if t in EN_STOP or len(t) <= 1:
            continue
        if aggressive and t in CLUSTER_STOP:
            continue
        yield t
    for run in CJK_RE.findall(text):
        if len(run) < 2:
            continue
        for t in jieba.lcut(run):
            t = t.strip()
            if len(t) >= 2 and t not in CJK_STOP:
                yield t
