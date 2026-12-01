# -*- coding: utf-8 -*-
"""论文引用小工具 - 核心逻辑（不依赖界面，可单独测试）"""
from __future__ import annotations

import csv
import functools
import io
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import jieba
import requests


def _load_terms() -> dict[str, str]:
    """加载中英术语对照表（terms.txt），让中文句子能匹配英文文献"""
    base = Path(__file__).parent
    if getattr(sys, 'frozen', False):        # 打包成 exe 后资源在临时解压目录
        base = Path(getattr(sys, '_MEIPASS', base))
    p = base / 'terms.txt'
    mapping = {}
    if p.exists():
        for line in p.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            cn, en = line.split('=', 1)
            cn, en = cn.strip().lower(), en.strip().lower()
            if cn and en:
                mapping[cn] = en
    return mapping


TERM_MAP = _load_terms()

# ============================================================
# 1. 数据结构
# ============================================================

@dataclass
class Reference:
    """一条参考文献"""
    key: str = ""
    authors: list = field(default_factory=list)
    title: str = ""
    year: str = ""
    venue: str = ""          # 期刊名 / 会议名 / 书名
    volume: str = ""
    issue: str = ""
    pages: str = ""
    type: str = "J"          # J期刊 M专著 C会议 D学位论文
    abstract: str = ""
    doi: str = ""
    publisher: str = ""
    address: str = ""
    url: str = ""
    source: str = "本地文献库"
    cited: str = ""           # 被引次数（联网检索源提供，用于判断权威性）

    def search_text(self) -> str:
        # 标题权重更高，重复一次
        return " ".join([self.title, self.title, self.abstract,
                         self.venue, " ".join(self.authors)])


@dataclass
class Sentence:
    """论文中的一个句子"""
    text: str
    para: int
    index: int
    need: bool = False
    reason: str = ""
    # 下面三个字段仅在使用原始 docx 时有效，用于把引用精确插回原位置
    para_idx: int = -1       # 原文档中的段落序号
    char_start: int = -1     # 句子在该段落文本中的起始位置
    char_end: int = -1       # 句子在该段落文本中的结束位置


# ============================================================
# 2. 文献库解析：BibTeX / RIS / CSV
# ============================================================

def _clean_latex(s: str) -> str:
    s = re.sub(r'\\[a-zA-Z]+\s*', '', s)
    s = s.replace('{', '').replace('}', '')
    s = s.replace('\\&', '&').replace('\\_', '_').replace('\\%', '%')
    return re.sub(r'\s+', ' ', s).strip()


def _split_authors(raw: str) -> list:
    if not raw:
        return []
    parts = re.split(r'\s+and\s+', raw, flags=re.I)
    return [_clean_latex(p).strip() for p in parts if p.strip()]


_TYPE_MAP = {
    'article': 'J', 'book': 'M', 'inproceedings': 'C', 'conference': 'C',
    'phdthesis': 'D', 'mastersthesis': 'D', 'techreport': 'R', 'incollection': 'M',
}


def parse_bibtex(text: str) -> list[Reference]:
    """解析 BibTeX 文本"""
    refs = []
    pattern = re.compile(r'@(\w+)\s*\{\s*([^,\n]+)\s*,(.*?)\n\s*\}', re.S | re.I)
    for m in pattern.finditer(text):
        bib_type, key, body = m.group(1), m.group(2).strip(), m.group(3)
        fields = {}
        # 逐字段扫描，兼容花括号嵌套
        for fm in re.finditer(r'(\w+)\s*=\s*', body, re.I):
            name = fm.group(1).lower()
            i = fm.end()
            while i < len(body) and body[i].isspace():
                i += 1
            if i >= len(body):
                continue
            if body[i] in '{("':
                close = {'{': '}', '(': ')', '"': '"'}[body[i]]
                depth, j = 0, i + 1
                while j < len(body):
                    if body[j] == body[i] and body[i] != '"':
                        depth += 1
                    elif body[j] == close:
                        if depth == 0:
                            break
                        depth -= 1
                    elif body[i] == '"' and body[j] == '"':
                        break
                    j += 1
                value = body[i + 1:j]
            else:
                j = i
                while j < len(body) and body[j] not in ',\n':
                    j += 1
                value = body[i:j]
            fields[name] = _clean_latex(value)
        refs.append(Reference(
            key=key,
            authors=_split_authors(fields.get('author', '')),
            title=fields.get('title', ''),
            year=fields.get('year', ''),
            venue=fields.get('journal') or fields.get('booktitle') or fields.get('publisher', ''),
            volume=fields.get('volume', ''),
            issue=fields.get('number', ''),
            pages=fields.get('pages', '').replace('--', '-'),
            type=_TYPE_MAP.get(bib_type.lower(), 'J'),
            abstract=fields.get('abstract', ''),
            doi=fields.get('doi', ''),
            publisher=fields.get('publisher', ''),
            address=fields.get('address', ''),
            url=fields.get('url', ''),
        ))
    return refs


def parse_ris(text: str) -> list[Reference]:
    """解析 RIS 文本"""
    refs, cur = [], {}
    tag_map = {
        'AU': 'authors', 'A1': 'authors', 'A2': 'authors',
        'TI': 'title', 'T1': 'title', 'PY': 'year', 'Y1': 'year',
        'JO': 'venue', 'JF': 'venue', 'JA': 'venue', 'T2': 'venue',
        'VL': 'volume', 'IS': 'issue', 'SP': 'pages', 'EP': 'pages',
        'AB': 'abstract', 'N2': 'abstract', 'DO': 'doi',
        'PB': 'publisher', 'CY': 'address', 'UR': 'url', 'ID': 'key',
    }
    ris_type = {'JOUR': 'J', 'BOOK': 'M', 'CONF': 'C', 'CPAPER': 'C', 'THES': 'D'}

    def flush():
        if not cur.get('title'):
            return
        authors = cur.get('authors', [])
        if isinstance(authors, str):
            authors = [a.strip() for a in re.split(r'[,;]', authors) if a.strip()]
        pages = cur.get('pages', '')
        if isinstance(pages, list):
            pages = f"{pages[0]}-{pages[1]}" if len(pages) == 2 else (pages[0] if pages else '')
        year = str(cur.get('year', ''))
        ym = re.search(r'(\d{4})', year)
        refs.append(Reference(
            key=cur.get('key', '') or f"R{len(refs)+1}",
            authors=authors, title=cur['title'],
            year=ym.group(1) if ym else year,
            venue=cur.get('venue', ''), volume=cur.get('volume', ''),
            issue=cur.get('issue', ''), pages=pages,
            type=ris_type.get(cur.get('TY', ''), 'J'),
            abstract=cur.get('abstract', ''), doi=cur.get('doi', ''),
            publisher=cur.get('publisher', ''), address=cur.get('address', ''),
            url=cur.get('url', ''),
        ))

    for line in text.splitlines():
        if len(line) < 3 or line[2:3] != '-':
            continue
        tag, val = line[:2], line[3:].strip()
        if tag == 'ER':
            flush()
            cur = {}
            continue
        if tag == 'TY':
            cur['TY'] = val
            continue
        name = tag_map.get(tag)
        if not name:
            continue
        if name == 'pages':
            if not isinstance(cur.get('pages'), list):
                cur['pages'] = []
            cur['pages'].append(val)
        elif name == 'authors':
            cur.setdefault('authors', []).append(val)
        else:
            cur[name] = val
    flush()
    return refs


_CSV_ALIASES = {
    'title': ['title', '题名', '标题', '题目'],
    'authors': ['authors', 'author', '作者'],
    'year': ['year', '年份', '出版年'],
    'venue': ['venue', 'journal', 'booktitle', '期刊', '刊名', '会议', '出版社'],
    'abstract': ['abstract', '摘要'],
    'doi': ['doi'],
    'type': ['type', '类型'],
    'volume': ['volume', '卷'],
    'issue': ['issue', 'number', '期'],
    'pages': ['pages', '页码'],
}


def parse_csv(text: str) -> list[Reference]:
    """解析 CSV 文献清单"""
    sample = text[:2000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        return []
    field_map = {}
    for f in reader.fieldnames:
        f_clean = f.strip().lower().lstrip('\ufeff')
        for canon, aliases in _CSV_ALIASES.items():
            if f_clean in aliases:
                field_map[canon] = f
                break
    refs = []
    for i, row in enumerate(reader, 1):
        def get(k):
            return (row.get(field_map.get(k, ''), '') or '').strip()
        title = get('title')
        if not title:
            continue
        authors = [a.strip() for a in re.split(r'[;；,，]', get('authors')) if a.strip()]
        refs.append(Reference(
            key=f"R{i}", authors=authors, title=title,
            year=re.sub(r'\D', '', get('year'))[:4], venue=get('venue'),
            abstract=get('abstract'), doi=get('doi'),
            type=get('type') or 'J', volume=get('volume'),
            issue=get('issue'), pages=get('pages'),
        ))
    return refs


def parse_endnote(text: str) -> list[Reference]:
    """解析 EndNote tagged 格式（%T 标题 / %A 作者...）。

    知网、百度学术、万方的"导出文献 → EndNote"下载的就是这种格式。
    """
    refs, cur = [], {}

    tag_map = {
        'A': 'authors', 'T': 'title', 'D': 'year', 'J': 'venue',
        'B': 'venue', 'V': 'volume', 'N': 'issue', 'P': 'pages',
        'X': 'abstract', 'R': 'doi', 'I': 'publisher',
        'C': 'address', 'U': 'url', 'F': 'key', 'W': 'venue',
    }
    enw_type = {
        'Journal Article': 'J', 'Journal': 'J',
        'Book': 'M', 'Book Chapter': 'M',
        'Conference Paper': 'C', 'Conference Proceedings': 'C',
        'Thesis': 'D', 'Dissertation': 'D', 'Report': 'R',
    }

    def flush():
        nonlocal cur
        if cur.get('title'):
            t = cur.get('type', '')
            refs.append(Reference(
                key=cur.get('key') or f"EN{len(refs)+1}",
                authors=cur.get('authors', []),
                title=cur.get('title', ''),
                year=cur.get('year', ''),
                venue=cur.get('venue', ''),
                volume=cur.get('volume', ''),
                issue=cur.get('issue', ''),
                pages=cur.get('pages', ''),
                type=enw_type.get(t, t if len(t) == 1 and t.isupper() else 'J'),
                abstract=cur.get('abstract', ''),
                doi=cur.get('doi', ''),
                publisher=cur.get('publisher', ''),
                address=cur.get('address', ''),
                url=cur.get('url', ''),
                source='EndNote 导出',
            ))
        cur = {}

    for line in text.splitlines():
        line = line.rstrip()
        m = re.match(r'^%([A-Z0-9])\s+(.*)$', line)
        if not m:
            continue
        tag, val = m.group(1), m.group(2).strip()
        # %0（文献类型）或 %T（标题）遇到下一条记录的标志 → 先保存上一条
        if tag == '0' or (tag == 'T' and cur.get('title')):
            flush()
        if tag == '0':                      # 文献类型行
            cur['type'] = val
            continue
        if tag == 'A':                      # 作者（一条记录可有多个 %A）
            cur.setdefault('authors', []).append(val)
            continue
        field = tag_map.get(tag)
        if field:
            if field == 'venue' and field in cur and val:
                continue                    # 期刊名只取第一个来源
            cur[field] = val
    flush()
    return refs


def parse_library(filename: str, content: str) -> list[Reference]:
    """按文件后缀/内容自动选择解析器"""
    name = filename.lower()
    if name.endswith('.bib') or content.lstrip().lower().startswith('@'):
        return parse_bibtex(content)
    if name.endswith('.ris') or re.search(r'^TY\s+-', content, re.M):
        return parse_ris(content)
    # EndNote tagged（知网/百度学术/万方导出）：行为 %X 加内容
    if name.endswith(('.enw', '.ciw')) or re.search(r'^%[A-Z0-9]\s+\S', content, re.M):
        return parse_endnote(content)
    return parse_csv(content)


# ============================================================
# 3. 论文解析：段落 -> 句子
# ============================================================

def extract_text(filename: str, raw: bytes) -> str:
    """从 txt / md / docx / pdf 中提取纯文本"""
    name = filename.lower()
    if name.endswith('.docx'):
        from docx import Document
        doc = Document(io.BytesIO(raw))
        return '\n'.join(p.text for p in doc.paragraphs if p.text.strip())
    if name.endswith('.pdf'):
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            pages = [page.extract_text() or '' for page in reader.pages]
            return '\n'.join(pages)
        except Exception as e:
            raise RuntimeError(
                f'PDF 文字提取失败（{e}）。常见原因：文件是扫描件（图片型 PDF，需先 OCR）、'
                '文件加密，或文件损坏。可尝试用 WPS 转成可复制文字后再粘贴进来。'
            )
    return raw.decode('utf-8', errors='ignore')


# 句子切分规则：中英文句末标点后切分（英文要求后接空格+大写/中文，避免切开小数点）
_SENT_SPLIT_RE = re.compile(r'(?<=[。！？!?；;])\s*|(?<=[.!?])\s+(?=[A-Z\u4e00-\u9fa5])')


def _split_paragraph_spans(para_text: str) -> list[tuple[str, int, int]]:
    """把一段文本切成句子，返回 [(句子文本, 起位置, 止位置)]，位置相对 para_text"""
    if len(para_text.strip()) < 6:
        return []
    results = []
    pos = 0
    boundaries = [m.end() for m in _SENT_SPLIT_RE.finditer(para_text)]
    boundaries.append(len(para_text))
    for end in boundaries:
        seg = para_text[pos:end]
        seg_stripped = seg.strip()
        if len(seg_stripped) >= 8:
            start_abs = pos + seg.find(seg_stripped)
            results.append((seg_stripped, start_abs, start_abs + len(seg_stripped)))
        pos = end
    return results


def split_sentences(text: str) -> list[Sentence]:
    """把论文切成句子，同时记录段落号（用于 txt / md / pdf / 粘贴文本）"""
    out = []
    idx = 0
    for pno, line in enumerate(text.splitlines()):
        for sent_text, _s, _e in _split_paragraph_spans(line):
            need, reason = judge_need(sent_text)
            out.append(Sentence(text=sent_text, para=pno, index=idx,
                                need=need, reason=reason))
            idx += 1
    return out


def split_sentences_in_docx(doc) -> list[Sentence]:
    """直接从原 Word 文档切句，记录真实段落索引与字符位置，供原位插入使用。

    产生的句子顺序与 index 和 split_sentences(extract_text(docx)) 完全一致。
    """
    out = []
    idx = 0
    for pno, para in enumerate(doc.paragraphs):
        for sent_text, s, e in _split_paragraph_spans(para.text):
            need, reason = judge_need(sent_text)
            out.append(Sentence(text=sent_text, para=pno, index=idx,
                                need=need, reason=reason,
                                para_idx=pno, char_start=s, char_end=e))
            idx += 1
    return out


# ============================================================
# 4. 判断哪些句子需要引用（规则版，无需 API）
# ============================================================

CITE_SIGNALS = [
    '研究表明', '研究发现', '研究显示', '已有研究', '相关研究', '前人研究',
    '文献', '据报道', '根据', '参见', '指出', '认为', '提出', '表明', '显示',
    '定义为', '称为', '源于', '始于', '该方法', '该算法', '该技术', '传统方法',
    '目前', '近年来', '普遍', '广泛', '显著', '约', '高达', '分别为',
    'according to', 'studies show', 'research', 'reported', 'previous work',
    'prior work', 'proposed', 'defined as', 'known as', 'et al',
]

DATA_PATTERN = re.compile(r'\d+(?:\.\d+)?\s*(?:%|％|倍|个百分点)')


def judge_need(sent: str) -> tuple[bool, str]:
    """返回 (是否需要引用, 原因)"""
    # 自己工作的描述通常不需要引用
    if re.search(r'本文|本研究|本章|我们', sent):
        return False, '描述的是本文自身工作，一般不引用'
    if re.search(r'实验结果|结果表明|本实验', sent):
        return False, '描述的是自己的实验结果，一般不引用'
    hit = [kw for kw in CITE_SIGNALS if kw.lower() in sent.lower()]
    score = len(hit)
    reasons = []
    if hit:
        reasons.append('含论断/来源信号词：' + '、'.join(hit[:3]))
    if DATA_PATTERN.search(sent):
        score += 2
        reasons.append('含具体数据')
    if re.search(r'(19|20)\d{2}\s*年?', sent):
        score += 1
        reasons.append('含年份')
    return score > 0, '；'.join(reasons) if reasons else '未发现明显论断信号'


# ============================================================
# 5. 中文分词 + BM25 检索
# ============================================================

STOPWORDS = set('''
的 了 和 是 在 也 都 而 及 与 或 一个 一种 一些 我们 本文 该 其 这 那 对 中 为 以 从 到
通过 基于 由于 关于 进行 实现 提出 研究 方法 结果 表明 显示 可以 能够 具有 使用 采用
the a an of and or in to for on with is are was were be been this that these those we our it its
as at by from into via using used use can may based proposed show shows shown results method methods
'''.split())


def tokenize(text: str) -> list[str]:
    text = text.lower().replace('-', ' ').replace('/', ' ')
    # 先把中文术语整体换成英文，避免分词把术语切碎
    extra_cn = []
    for cn, en in sorted(TERM_MAP.items(), key=lambda x: -len(x[0])):
        if cn in text:
            extra_cn.append(cn)
            text = text.replace(cn, ' ' + en + ' ')
    words = jieba.lcut(text) + extra_cn
    out = []
    for w in words:
        w = w.strip()
        if len(w) < 2 or w in STOPWORDS:
            continue
        if not re.search(r'[\u4e00-\u9fa5a-z0-9]', w):
            continue
        if w.isdigit() and len(w) < 4:
            continue
        # 极简词干：复数去掉尾部 s，让 parameters 能匹配 parameter
        if w.endswith('s') and len(w) > 3 and not w.endswith('ss'):
            w = w[:-1]
        out.append(w)
    return out


def build_search_query(sent: str) -> str:
    """把中文句子转成英文检索词，供 OpenAlex/Crossref 使用。

    英文检索源用中文整句去搜，命中的往往是中文标题的无关文献；
    这里先用 terms.txt 把中文术语换成英文，再拼成简洁的英文检索式。
    """
    text = sent.lower().replace('-', ' ').replace('/', ' ')
    # 中文术语 -> 英文（长词优先，避免「语言模型」先被「模型」替换）
    for cn, en in sorted(TERM_MAP.items(), key=lambda x: -len(x[0])):
        if cn in text:
            text = text.replace(cn, ' ' + en + ' ')
    # 只取英文词（中文词对英文检索源无效）
    words = re.findall(r'[a-z][a-z0-9]{2,}', text)
    seen, out = set(), []
    for w in words:
        if w in STOPWORDS or w in seen or w.isdigit():
            continue
        seen.add(w)
        out.append(w)
    # 英文原句：直接返回前 12 个实词
    if not out:
        out = [w for w in re.findall(r'[a-z][a-z0-9]{2,}', sent.lower())
               if w not in STOPWORDS][:12]
    return ' '.join(out[:12])


class BM25:
    """简易 BM25 排序，纯本地无依赖"""

    def __init__(self, texts: list[str], k1: float = 1.5, b: float = 0.75):
        self.docs = [tokenize(t) for t in texts]
        self.n = max(len(self.docs), 1)
        self.avgdl = sum(len(d) for d in self.docs) / self.n
        self.k1, self.b = k1, b
        self.tf = []
        self.df = {}
        for d in self.docs:
            counts = {}
            for w in d:
                counts[w] = counts.get(w, 0) + 1
            self.tf.append(counts)
            for w in counts:
                self.df[w] = self.df.get(w, 0) + 1

    def score(self, query: str) -> list[float]:
        q = tokenize(query)
        scores = []
        for i, counts in enumerate(self.tf):
            s = 0.0
            dl = max(len(self.docs[i]), 1)
            for w in q:
                f = counts.get(w, 0)
                if not f:
                    continue
                df = self.df.get(w, 0)
                idf = math.log(1 + (self.n - df + 0.5) / (df + 0.5))
                s += idf * f * (self.k1 + 1) / (
                    f + self.k1 * (1 - self.b + self.b * dl / self.avgdl)
                )
            scores.append(s)
        return scores


def support_level(sent: str, ref: Reference) -> tuple[str, float]:
    """粗略判断文献是否支撑论断：关键词覆盖率（仅作提示，必须人工核对）"""
    q = set(tokenize(sent))
    d = set(tokenize(ref.search_text()))
    t = set(tokenize(ref.title))
    if not q or not d:
        return '待核对', 0.0
    cover = len(q & d) / len(q)
    title_cover = len(q & t) / len(q) if t else 0.0
    score = min(1.0, cover * 0.75 + title_cover * 0.25)
    if score >= 0.32:
        return '较高', score
    if score >= 0.18:
        return '一般', score
    return '较低', score


# ============================================================
# 6. 在线检索 OpenAlex（免费、无需注册）
# ============================================================

def _invert_abstract(inv: dict | None) -> str:
    if not inv:
        return ''
    pos = {}
    for word, idxs in inv.items():
        for i in idxs:
            pos[i] = word
    return ' '.join(pos[i] for i in sorted(pos))


@functools.lru_cache(maxsize=1024)
def search_scholar(query: str, per_page: int = 5, timeout: int = 12) -> list[Reference]:
    """从 Semantic Scholar 检索（免费无 key，相关性好，带被引次数）。

    未登录调用限流较严（常返回 429），失败自动重试一次；
    再失败就返回空列表，由 OpenAlex 兜底。
    """
    for attempt in range(2):
        try:
            r = requests.get(
                'https://api.semanticscholar.org/graph/v1/paper/search',
                params={'query': query, 'limit': per_page,
                        'fields': 'title,abstract,year,authors,venue,'
                                  'externalIds,citationCount,publicationTypes'},
                timeout=timeout,
            )
            r.raise_for_status()
            results = r.json().get('data', [])
            break
        except Exception:
            results = None
            if attempt == 0:
                import time
                time.sleep(1.5)
    if not results:
        return []
    return _parse_scholar(results)


def _parse_scholar(results: list) -> list[Reference]:
    refs = []
    for w in results:
        if not w.get('title'):
            continue
        authors = [a.get('name', '') for a in w.get('authors', [])]
        authors = [a for a in authors if a]
        types = [t.lower() for t in (w.get('publicationTypes') or [])]
        rtype = 'C' if 'conference' in types else (
            'M' if 'book' in types else 'J')
        doi = (w.get('externalIds') or {}).get('DOI', '')
        refs.append(Reference(
            key=(w.get('paperId') or f"S2{len(refs)+1}"),
            authors=authors,
            title=w.get('title') or '',
            year=str(w.get('year') or ''),
            venue=w.get('venue') or '',
            type=rtype,
            abstract=w.get('abstract') or '',
            doi=doi,
            url=('https://doi.org/' + doi) if doi
                else ('https://www.semanticscholar.org/paper/' +
                      (w.get('paperId') or '')),
            source='Semantic Scholar 在线检索',
            cited=str(w.get('citationCount') or ''),
        ))
    return refs


@functools.lru_cache(maxsize=1024)
def search_openalex(query: str, per_page: int = 5, timeout: int = 20) -> list[Reference]:
    """从 OpenAlex 检索候选文献；失败时返回空列表，不影响离线使用"""
    try:
        r = requests.get(
            'https://api.openalex.org/works',
            params={'search': query, 'per-page': per_page,
                    'mailto': 'citation-tool-user@example.com'},
            timeout=timeout,
        )
        r.raise_for_status()
        results = r.json().get('results', [])
    except Exception:
        return []

    refs = []
    for w in results:
        authors = [a.get('author', {}).get('display_name', '')
                   for a in w.get('authorships', [])]
        authors = [a for a in authors if a]
        loc = w.get('primary_location') or {}
        src = loc.get('source') or {}
        year = str(w.get('publication_year') or '')
        refs.append(Reference(
            key=w.get('id', '').split('/')[-1] or f"OA{len(refs)+1}",
            authors=authors,
            title=w.get('title') or w.get('display_name') or '',
            year=year,
            venue=src.get('display_name', ''),
            type='J',
            abstract=_invert_abstract(w.get('abstract_inverted_index')),
            doi=(w.get('doi') or '').replace('https://doi.org/', ''),
            url=w.get('doi') or w.get('id', ''),
            source='OpenAlex 在线检索',
            cited=str(w.get('cited_by_count') or ''),
        ))
    return refs


@functools.lru_cache(maxsize=1024)
def search_crossref(query: str, per_page: int = 5, timeout: int = 20) -> list[Reference]:
    """OpenAlex 不可用时的备用在线检索源，同样免费无需 key"""
    try:
        r = requests.get(
            'https://api.crossref.org/works',
            params={'query.bibliographic': query, 'rows': per_page,
                    'mailto': 'citation-tool-user@example.com'},
            timeout=timeout,
        )
        r.raise_for_status()
        items = r.json().get('message', {}).get('items', [])
    except Exception:
        return []

    refs = []
    for w in items:
        title = (w.get('title') or [''])[0]
        authors = []
        for a in w.get('author', [])[:6]:
            name = f"{a.get('family', '')}, {a.get('given', '')}".strip(', ')
            if name:
                authors.append(name)
        date_obj = w.get('published-print') or w.get('published-online') or w.get('issued') or {}
        parts = date_obj.get('date-parts') or [[]]
        year = str(parts[0][0]) if parts and parts[0] else ''
        refs.append(Reference(
            key=w.get('DOI', '') or f"CR{len(refs) + 1}",
            authors=authors, title=title, year=year,
            venue=(w.get('container-title') or [''])[0],
            volume=w.get('volume', ''), issue=w.get('issue', ''),
            pages=w.get('page', ''),
            abstract=re.sub(r'<[^>]+>', '', w.get('abstract', '')),
            doi=w.get('DOI', ''), url=w.get('URL', ''),
            source='Crossref 在线检索',
            cited=str(w.get('is-referenced-by-count') or ''),
        ))
    return refs


@functools.lru_cache(maxsize=1024)
def search_arxiv(query: str, per_page: int = 5, timeout: int = 20) -> list[Reference]:
    """arXiv 预印本检索（免费、限流宽松，计算机类文献很全）"""
    import xml.etree.ElementTree as ET
    try:
        r = requests.get(
            'https://export.arxiv.org/api/query',
            params={'search_query': 'all:' + query,
                    'max_results': per_page},
            timeout=timeout,
        )
        r.raise_for_status()
        root = ET.fromstring(r.text)
        ns = {'a': 'http://www.w3.org/2005/Atom',
              'x': 'http://arxiv.org/schemas/atom'}
        entries = root.findall('a:entry', ns)
    except Exception:
        return []

    refs = []
    for e in entries:
        title = (e.findtext('a:title', '', ns) or '').strip().replace('\n', ' ')
        if not title:
            continue
        authors = [(a.findtext('a:name', '', ns) or '').strip()
                   for a in e.findall('a:author', ns)]
        authors = [a for a in authors if a]
        published = e.findtext('a:published', '', ns) or ''
        abstract = (e.findtext('a:summary', '', ns) or '').strip()
        urlid = (e.findtext('a:id', '', ns) or '').strip()
        doi = (e.findtext('x:doi', '', ns) or '').strip()
        paper_id = urlid.split('/abs/')[-1] or str(len(refs) + 1)
        refs.append(Reference(
            key='arXiv:' + paper_id,
            authors=authors, title=title,
            year=published[:4],
            venue='arXiv preprint',
            type='J',
            abstract=abstract,
            doi=doi, url=urlid,
            source='arXiv 在线检索',
        ))
    return refs


# ============================================================
# 7. 可选 LLM 增强（DeepSeek / OpenAI 兼容接口）
# ============================================================

def llm_check(api_key: str, base_url: str, model: str, sent: str, ref: Reference,
              timeout: int = 60) -> tuple[str, str]:
    """让大模型判断摘要是否支持该论断。返回 (结论, 理由)"""
    prompt = (
        "你是一名严谨的学术助手。请判断下面的参考文献摘要是否能够支撑论文中的论断。\n"
        f"论文论断：{sent}\n"
        f"文献题名：{ref.title}\n"
        f"文献摘要：{ref.abstract[:1200]}\n"
        "只回答 JSON：{\"answer\": \"支持/部分支持/不支持\", \"reason\": \"一句话理由\"}"
    )
    try:
        r = requests.post(
            base_url.rstrip('/') + '/chat/completions',
            headers={'Authorization': f'Bearer {api_key}',
                     'Content-Type': 'application/json'},
            json={'model': model, 'messages': [{'role': 'user', 'content': prompt}],
                  'temperature': 0},
            timeout=timeout,
        )
        r.raise_for_status()
        content = r.json()['choices'][0]['message']['content']
        m = re.search(r'\{.*?\}', content, re.S)
        if m:
            import json
            data = json.loads(m.group(0))
            return data.get('answer', '待核对'), data.get('reason', '')
    except Exception as e:
        return '待核对', f'智能核对未成功：{e}'
    return '待核对', ''


# ============================================================
# 8. GB/T 7714-2015 格式化
# ============================================================

def _is_chinese(s: str) -> bool:
    return bool(re.search(r'[\u4e00-\u9fa5]', s))


def _abbr_author(name: str) -> str:
    """英文作者转 GB/T 7714 的『姓 名缩写』形式；中文作者保持原样"""
    name = name.strip()
    if _is_chinese(name) or not name:
        return name
    if ',' in name:
        last, first = [x.strip() for x in name.split(',', 1)]
        initials = ' '.join(p[0].upper() for p in first.split() if p)
        return f"{last} {initials}".strip()
    parts = name.split()
    if len(parts) >= 2:
        # 已是「姓 缩写」形式（如 Zhang S）就保持原样，不要反转
        if len(parts[1]) == 1:
            return name
        # 西式「名 姓」（如 Yann LeCun）转成「LeCun Y」
        return f"{parts[-1]} {parts[0][0].upper()}"
    return name


def format_authors(authors: list) -> str:
    if not authors:
        return '佚名'
    abbreviated = [_abbr_author(a) for a in authors]
    if len(abbreviated) > 3:
        head = ', '.join(abbreviated[:3])
        return head + ('，等' if _is_chinese(head) else ', et al')
    return ', '.join(abbreviated)


def format_gb7714(ref: Reference) -> str:
    a = format_authors(ref.authors)
    t = ref.title
    y = ref.year
    if ref.type == 'M':
        s = f"{a}. {t}[M]. "
        if ref.address:
            s += f"{ref.address}: "
        s += f"{ref.publisher or ref.venue}, {y}".rstrip(', ')
        return s + '.'
    if ref.type == 'D':
        return f"{a}. {t}[D]. {ref.venue or ref.publisher}, {y}.".rstrip(', ')
    if ref.type == 'C':
        s = f"{a}. {t}[C]//{ref.venue}"
        if y:
            s += f", {y}"
        if ref.pages:
            s += f": {ref.pages}"
        return s + '.'
    # 默认期刊
    s = f"{a}. {t}[J]. {ref.venue}"
    if y:
        s += f", {y}"
    if ref.volume:
        s += f", {ref.volume}"
    if ref.issue:
        s += f"({ref.issue})"
    if ref.pages:
        s += f": {ref.pages}"
    return s + '.'


def format_apa(ref: Reference) -> str:
    a = ', '.join(ref.authors[:3]) + ('...' if len(ref.authors) > 3 else '')
    s = f"{a} ({ref.year}). {ref.title}."
    if ref.venue:
        s += f" {ref.venue}."
    if ref.doi:
        s += f" https://doi.org/{ref.doi}"
    return s


# ============================================================
# 8b. 自定义参考文献格式（用户给定模板）
# ============================================================

# 可用占位符及其含义（界面上直接展示给用户）
FORMAT_FIELDS = {
    'authors': '作者列表（按格式自动处理，如 Zhang S, Li M, et al）',
    'author': '第一作者',
    'title': '文献标题',
    'type': '文献类型码（J期刊/M专著/C会议/D学位论文）',
    'journal': '期刊名 / 会议名 / 出版社',
    'year': '年份',
    'volume': '卷',
    'issue': '期',
    'pages': '页码',
    'doi': 'DOI',
}

# 预设模板速查（用户可在此基础上修改）
PRESET_TEMPLATES = {
    'GB/T 7714-2015': '{authors}. {title}[{type}]. {journal}, {year}, {volume}({issue}): {pages}.',
    'APA': '{authors} ({year}). {title}. {journal}.',
    'MLA': '{authors}. "{title}." {journal}, {year}.',
    'IEEE': '{authors}, "{title}," {journal}, vol. {volume}, no. {issue}, pp. {pages}, {year}.',
}


def _field_values(ref: Reference) -> dict[str, str]:
    """取出模板占位符对应的值"""
    authors_abbr = [_abbr_author(a) for a in ref.authors]
    return {
        'authors': format_authors(ref.authors),
        'author': authors_abbr[0] if authors_abbr else '',
        'title': ref.title,
        'type': ref.type,
        'journal': ref.venue or ref.publisher,
        'year': ref.year,
        'volume': ref.volume,
        'issue': ref.issue,
        'pages': ref.pages,
        'doi': ref.doi,
    }


def format_custom(ref: Reference, template: str) -> str:
    """按用户给定模板渲染一条参考文献；空字段连同其标点一起清掉。"""
    values = _field_values(ref)

    def repl(match):
        return values.get(match.group(1), '')

    text = re.sub(r'\{(\w+)\}', repl, template)

    # 去掉因字段为空而留下的孤立标点/空括号
    text = re.sub(r'\(\s*\)|\[\s*\]', '', text)
    text = re.sub(r'\s*,\s*(?=[,.:;)\]])', '', text)
    text = re.sub(r'\s*[,:]\s*(?=\.)', '', text)
    text = re.sub(r'\.\s*\.', '.', text)
    text = re.sub(r'\s{2,}', ' ', text)
    return text.strip().strip(' ,;:')


def validate_template(template: str) -> tuple[bool, str]:
    """检查模板里的占位符是否都合法"""
    unknown = [k for k in re.findall(r'\{(\w+)\}', template) if k not in FORMAT_FIELDS]
    if unknown:
        return False, '未知占位符：' + '、'.join('{' + u + '}' for u in unknown)
    if not re.search(r'\{title\}', template):
        return False, '模板里至少要有 {title}（文献标题）'
    return True, '模板可用'


def format_reference(ref: Reference, style: str = 'gb7714',
                     custom_template: str = '') -> str:
    """统一出口：按所选格式渲染一条参考文献"""
    if style == 'apa':
        return format_apa(ref)
    if style == 'custom':
        return format_custom(ref, custom_template or PRESET_TEMPLATES['GB/T 7714-2015'])
    return format_gb7714(ref)


# ============================================================
# 9. 生成带引用的结果
# ============================================================

def apa_inline(ref: Reference) -> str:
    """APA 正文引用：(作者, 年份)"""
    if not ref.authors:
        return f"({ref.year or 'n.d.'})"
    def surname(name: str) -> str:
        name = name.strip()
        if ',' in name:
            return name.split(',')[0].strip()
        return name.split()[-1]
    first = surname(ref.authors[0])
    if len(ref.authors) >= 3:
        return f"({first} et al., {ref.year})"
    if len(ref.authors) == 2:
        return f"({first} & {surname(ref.authors[1])}, {ref.year})"
    return f"({first}, {ref.year})"


def render_result(sentences: list[Sentence], chosen: dict[int, Reference],
                  style: str = 'gb7714', custom_template: str = ''
                  ) -> tuple[str, list[str]]:
    """chosen: {句子index: 选中的文献} -> (带引用正文, 参考文献列表)"""
    order: list[str] = []
    by_key: dict[str, Reference] = {}
    parts: dict[int, list[str]] = {}
    for s in sentences:
        mark = ''
        if s.index in chosen:
            ref = chosen[s.index]
            by_key[ref.key] = ref
            if ref.key not in order:
                order.append(ref.key)
            if style == 'apa':
                mark = ' ' + apa_inline(ref)
            else:
                mark = f"[{order.index(ref.key) + 1}]"
        parts.setdefault(s.para, []).append(s.text + mark)

    body = '\n\n'.join(''.join(parts[p]) for p in sorted(parts))
    ref_lines = [
        f"[{i}] {format_reference(by_key[k], style, custom_template)}"
        for i, k in enumerate(order, 1)
    ]
    return body, ref_lines


def to_docx(body: str, ref_lines: list[str]) -> bytes:
    """从纯文本导出为新的 docx 文件（用于 txt/md/pdf 输入）"""
    from docx import Document
    from docx.shared import Pt
    doc = Document()
    for para in body.split('\n\n'):
        p = doc.add_paragraph()
        # 把 [n] 变成上标
        for seg in re.split(r'(\[\d+\])', para):
            if not seg:
                continue
            run = p.add_run(seg)
            if re.fullmatch(r'\[\d+\]', seg):
                run.font.superscript = True
                run.font.size = Pt(9)
    if ref_lines:
        doc.add_heading('参考文献', level=1)
        for line in ref_lines:
            doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def insert_citations_in_docx(raw: bytes, sentences: list[Sentence],
                             chosen: dict[int, Reference],
                             style: str = 'gb7714',
                             custom_template: str = '') -> bytes:
    """在原始 docx 的副本上原位插入引用编号，完整保留图片/表格/公式/样式。

    原理：不重建文档，只在既有段落的 run 中定位句子末尾，插入一个上标 run。
    """
    from copy import deepcopy
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    doc = Document(io.BytesIO(raw))

    # 计算引用编号（顺序与 render_result 完全一致）
    order: list[str] = []
    by_key: dict[str, Reference] = {}
    marks: dict[int, str] = {}
    for s in sentences:
        if s.index in chosen:
            ref = chosen[s.index]
            by_key[ref.key] = ref
            if ref.key not in order:
                order.append(ref.key)
            num = order.index(ref.key) + 1
            marks[s.index] = apa_inline(ref) if style == 'apa' else f'[{num}]'

    # 按段落倒序插（从后往前），避免插入操作影响前面的字符位置
    by_para: dict[int, list[Sentence]] = {}
    for s in sentences:
        if s.index in marks and s.para_idx >= 0:
            by_para.setdefault(s.para_idx, []).append(s)

    def _append_superscript(run, mark: str, apa: bool):
        """在一个 run 后追加引用标记 run（GB/T 上标；APA 正常正文）"""
        new_run = OxmlElement('w:r')
        if not apa:
            rPr = OxmlElement('w:rPr')
            vert = OxmlElement('w:vertAlign')
            vert.set(qn('w:val'), 'superscript')
            rPr.append(vert)
            new_run.append(rPr)
        t = OxmlElement('w:t')
        t.set(qn('xml:space'), 'preserve')
        t.text = mark
        new_run.append(t)
        run._r.addnext(new_run)

    def _insert_at(para, char_end: int, mark: str, apa: bool):
        """在段落的第 char_end 个字符处插入标记"""
        runs = para.runs
        if not runs:
            para.add_run(mark)
            return
        acc = 0
        target = None
        local = 0
        for r in runs:
            tlen = len(r.text)
            if acc + tlen >= char_end:
                target = r
                local = char_end - acc
                break
            acc += tlen
        if target is None:
            target = runs[-1]
            local = len(target.text)

        text = target.text
        if local >= len(text):
            # 正好在 run 末尾：直接在其后插入
            _append_superscript(target, mark, apa)
        else:
            # 在 run 中间：拆成左右两段，中间插入标记
            left, right = text[:local], text[local:]
            left_el = target._r
            right_el = deepcopy(left_el)
            # 清理右段的文本节点
            for child in list(right_el):
                if child.tag in (qn('w:t'), qn('w:br'), qn('w:tab'), qn('w:cr')):
                    right_el.remove(child)
            rt = OxmlElement('w:t')
            rt.set(qn('xml:space'), 'preserve')
            rt.text = right
            right_el.append(rt)
            # 左段只保留 left 文本
            for child in list(left_el):
                if child.tag in (qn('w:t'), qn('w:br'), qn('w:tab'), qn('w:cr')):
                    left_el.remove(child)
            lt = OxmlElement('w:t')
            lt.set(qn('xml:space'), 'preserve')
            lt.text = left
            left_el.append(lt)
            _append_superscript(target, mark, apa)
            # 上标 run 插在左段之后，右段再插到上标之后
            sup = left_el.getnext()
            if sup is not None:
                sup.addnext(right_el)
            else:
                left_el.addnext(right_el)

    is_apa = style == 'apa'
    for pidx, items in by_para.items():
        if pidx >= len(doc.paragraphs):
            continue
        para = doc.paragraphs[pidx]
        for s in sorted(items, key=lambda x: x.char_end, reverse=True):
            _insert_at(para, s.char_end, marks[s.index], is_apa)

    # 在文末追加参考文献（不动已有任何内容）
    if order:
        doc.add_heading('参考文献', level=1)
        for i, k in enumerate(order, 1):
            prefix = '' if is_apa else f'[{i}] '
            line = format_reference(by_key[k], style, custom_template)
            doc.add_paragraph(prefix + line)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ============================================================
# 10. 组装：为每个句子找候选文献
# ============================================================

def _search_online_merged(query: str, sent: str, topn: int) -> list[Reference]:
    """联网检索：Semantic Scholar → OpenAlex → arXiv 依次尝试，
    全部失败再用 Crossref。去重时同时按 key 和 DOI 判重。"""
    primary = [search_scholar, search_openalex, search_arxiv]
    en = []
    for fn in primary:
        en = fn(query, per_page=topn)
        if en:
            break
    cn = []
    if len(en) < topn:
        for fn in primary:
            cn = fn(sent, per_page=topn)
            if cn:
                break
    if not en and not cn:
        en = search_crossref(query, per_page=topn)
        cn = search_crossref(sent, per_page=topn) if not en else []

    seen, out = set(), []
    for r in en + cn:
        if not r.title:
            continue
        doi = (r.doi or '').lower()
        if r.key in seen or (doi and doi in seen):
            continue
        seen.add(r.key)
        if doi:
            seen.add(doi)
        out.append(r)
    return out


def _authority_rerank(merged: list[Reference], topn: int) -> list[Reference]:
    """相关度为主、被引量加辅的重排：排名差一档内，高被引（≤1000+）
    可以反超；相关度差两档以上的不会被被引量追平。"""
    def score(pair):
        i, r = pair
        try:
            c = int(getattr(r, 'cited', '') or 0)
        except ValueError:
            c = 0
        return (topn - i) * 2 + min(c, 1000) / 1000 * topn
    return [r for _, r in sorted(enumerate(merged), key=lambda x: -score(x))]


def build_suggestions(sentences: list[Sentence], library: list[Reference],
                      topn: int = 3, use_online: bool = False,
                      api_key: str = '', base_url: str = '',
                      model: str = 'deepseek-chat',
                      progress_cb=None) -> list[dict]:
    """返回 [{'sentence': Sentence, 'candidates': [{'ref','score','level','reason'}]}]

    progress_cb(done, total)：可选回调，用于界面显示进度。
    """
    need_sents = [s for s in sentences if s.need]
    total = len(need_sents)
    results = []
    for done, s in enumerate(need_sents, 1):
        if progress_cb:
            progress_cb(done, total)

        # ---- 本地文献库：按 BM25 排序 ----
        local_ranked = []
        if library:
            bm_local = BM25([r.search_text() for r in library])
            scores = bm_local.score(s.text)
            local_ranked = sorted(zip(scores, library), key=lambda x: -x[0])

        # ---- 联网检索：Semantic Scholar / OpenAlex / Crossref 三级降级 ----
        online_ranked = []
        if use_online:
            query = build_search_query(s.text)
            merged = _search_online_merged(query, s.text, topn)
            if not merged and not library:
                merged = [Reference(key='__offline__',
                                    title='（联网检索暂不可用）请手动提供文献库，或稍后重试',
                                    source='提示')]
            if merged:
                # 权威性加权：相关度优先，同档里高被引的文献往前挪
                merged = _authority_rerank(merged, topn)
                # score 用 -序号 排序，展示时转成"检索排序"文案。
                online_ranked = [(-i, r) for i, r in enumerate(merged)]

        # ---- 交错合并：本地库第1名、联网第1名、本地库第2名、联网第2名… ----
        merged_cands = []
        local_keys = {r.key for _r, r in local_ranked}
        for i in range(max(len(local_ranked), len(online_ranked))):
            if i < len(local_ranked):
                sc, ref = local_ranked[i]
                merged_cands.append((sc, ref))
            if i < len(online_ranked):
                sc, ref = online_ranked[i]
                if ref.key not in local_keys:
                    merged_cands.append((sc, ref))
        if not merged_cands:
            continue

        cands = []
        for score, ref in merged_cands[:topn]:
            level, ratio = support_level(s.text, ref)
            reason = ''
            # AI 核对只看每句的第一候选（控制调用次数和等待时间）
            if api_key and ratio < 0.45 and not cands:
                ans, reason = llm_check(api_key, base_url, model, s.text, ref)
                if ans == '支持':
                    level = '较高（AI 核对）'
                elif ans == '不支持':
                    level = '不支持'
            if score <= 0 and ref.source != '本地文献库':
                # 联网来源：score 存的是负的检索序号
                shown_score = f'检索排序第{-score + 1}位'
            else:
                shown_score = round(score, 2)
            cands.append({'ref': ref, 'score': shown_score,
                          'level': level, 'ratio': round(ratio, 2),
                          'reason': reason})
        results.append({'sentence': s, 'candidates': cands})
    return results
