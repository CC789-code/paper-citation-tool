# -*- coding: utf-8 -*-
"""
论文引用小助手 —— 自建 Web 服务器（纯 Python 标准库，不依赖 Streamlit）

启动：python server.py
然后浏览器打开 http://localhost:8800
"""
import base64
import io
import json
import os
import pickle
import re
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import core  # noqa: E402

# 打包成 exe 后：资源文件（网页、术语表）解压到临时目录 _MEIPASS，
# 可写文件（工作状态）放在 exe 旁边，避免写进会被删除的临时目录。
if getattr(sys, 'frozen', False):
    HERE = getattr(sys, '_MEIPASS', HERE)          # 只读资源位置
    _WORKDIR = os.path.dirname(sys.executable)     # exe 所在文件夹
else:
    _WORKDIR = HERE

# 云平台（Render 等）通过 PORT 环境变量指定监听端口
PORT = int(os.environ.get('PORT') or os.environ.get('CITATION_PORT') or 8800)

# ---------------------------------------------------------------
# 多用户会话：每个浏览器一个独立空间（Cookie 里的 sid 区分），
# 互不干扰，适合部署到公网给多人同时使用。
# ---------------------------------------------------------------
SESSION_DIR = os.path.join(_WORKDIR, 'sessions')
SESSION_TTL = 72 * 3600          # 会话保存在磁盘上 3 天，过期自动清理

DEFAULT_SESSION = {
    'sentences': [],           # list[Sentence]
    'library': [],             # list[Reference]
    'original_docx': None,     # bytes | None
    'paper_name': '',
    'style': 'gb7714',
    'custom_template': core.PRESET_TEMPLATES['GB/T 7714-2015'],
    'topn': 3,
    'use_online': False,
    'suggestions': [],         # build_suggestions 结果
    'chosen': {},              # 句子 index -> ref key
    'ref_pool': {},            # key -> Reference
    'api_key': '',             # 可选：AI 核对用的 API Key
    'base_url': 'https://api.deepseek.com',
    'model': 'deepseek-chat',
    '_ts': 0,                  # 最后活跃时间
}

SESSIONS: dict[str, dict] = {}           # sid -> 会话状态
PROG: dict[str, dict] = {}               # sid -> 生成进度
SESSION_LOCKS: dict[str, threading.Lock] = {}
_SESSIONS_GUARD = threading.Lock()
CURRENT_SID = threading.local()          # 当前请求线程正在处理的会话


class _StateProxy:
    """让所有 handler 里的 STATE['x'] 自动落到"当前请求的会话"上，
    handler 代码完全不用改。"""

    def _d(self) -> dict:
        sid = getattr(CURRENT_SID, 'sid', None)
        if sid is None:                     # 理论不会发生，兜底
            sid = CURRENT_SID.sid = new_session()
        return SESSIONS[sid]

    def __getitem__(self, k):
        return self._d()[k]

    def __setitem__(self, k, v):
        self._d()[k] = v

    def get(self, k, default=None):
        return self._d().get(k, default)

    def setdefault(self, k, default=None):
        return self._d().setdefault(k, default)

    def __contains__(self, k):
        return k in self._d()


STATE = _StateProxy()


def new_session(sid: str | None = None) -> str:
    sid = sid or uuid.uuid4().hex
    with _SESSIONS_GUARD:
        if sid not in SESSIONS:
            st = dict(DEFAULT_SESSION)
            st['_ts'] = time.time()
            SESSIONS[sid] = st
    return sid


def session_lock(sid: str) -> threading.Lock:
    with _SESSIONS_GUARD:
        return SESSION_LOCKS.setdefault(sid, threading.Lock())


def cleanup_expired_sessions():
    """删除过期（3 天未活跃）和空会话的磁盘文件与内存条目"""
    now = time.time()
    with _SESSIONS_GUARD:
        dead = [sid for sid, st in SESSIONS.items()
                if now - st.get('_ts', 0) > SESSION_TTL
                or (not st.get('sentences') and not st.get('library'))]
    for sid in dead:
        if getattr(CURRENT_SID, 'sid', None) == sid:
            continue                        # 当前正在用的会话不删
        with _SESSIONS_GUARD:
            SESSIONS.pop(sid, None)
            SESSION_LOCKS.pop(sid, None)
            PROG.pop(sid, None)
        try:
            os.remove(os.path.join(SESSION_DIR, sid + '.pkl'))
        except OSError:
            pass


def save_state():
    """把当前会话保存到磁盘（重启服务器不丢数据）"""
    sid = getattr(CURRENT_SID, 'sid', None)
    if sid is None:
        return
    SESSIONS[sid]['_ts'] = time.time()
    try:
        os.makedirs(SESSION_DIR, exist_ok=True)
        with open(os.path.join(SESSION_DIR, sid + '.pkl'), 'wb') as f:
            pickle.dump(SESSIONS[sid], f)
    except Exception as e:
        print('状态保存失败：', e)


def load_all_sessions():
    """启动时恢复磁盘上的所有会话"""
    if not os.path.isdir(SESSION_DIR):
        return
    now = time.time()
    for fn in os.listdir(SESSION_DIR):
        if not fn.endswith('.pkl'):
            continue
        sid = fn[:-4]
        try:
            with open(os.path.join(SESSION_DIR, fn), 'rb') as f:
                data = pickle.load(f)
            if isinstance(data, dict) and 'sentences' in data:
                if now - data.get('_ts', now) <= SESSION_TTL:
                    SESSIONS[sid] = data
                    SESSIONS[sid].setdefault('suggestions', [])
                    SESSIONS[sid].setdefault('chosen', {})
                    SESSIONS[sid].setdefault('ref_pool', {})
        except Exception as e:
            print('会话恢复失败（忽略 %s…）：%s' % (sid[:8], e))
    print('已恢复 %d 个会话' % len(SESSIONS))

SAMPLE_REF = core.Reference(key='sample', authors=['Zhang S', 'Li M'],
                            title='示例文献标题', year='2024',
                            venue='示例期刊', volume='12', issue='3',
                            pages='45-52', type='J', doi='10.1000/demo')

MAX_BODY = 64 * 1024 * 1024  # 64MB


def ref_to_dict(r: core.Reference, with_fmt: str = '') -> dict:
    d = {
        'key': r.key, 'authors': r.authors, 'title': r.title,
        'year': r.year, 'venue': r.venue, 'volume': r.volume,
        'issue': r.issue, 'pages': r.pages, 'type': r.type,
        'doi': r.doi, 'source': r.source,
        'cited': getattr(r, 'cited', ''),
    }
    if with_fmt:
        d['fmt'] = core.format_reference(r, with_fmt, STATE['custom_template'])
    return d


def dec(b64: str) -> bytes:
    return base64.b64decode(b64)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    # ---------- helpers ----------
    def _ensure_session(self):
        """从 Cookie 找到会话；没有就新建并准备 Set-Cookie"""
        sid = None
        for part in (self.headers.get('Cookie') or '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == 'sid' and re.fullmatch(r'[a-f0-9]{32}', v):
                sid = v
        if sid and sid in SESSIONS:
            self._set_cookie = None
        else:
            sid = new_session(sid)
            self._set_cookie = ('sid=%s; Path=/; Max-Age=604800; '
                                'SameSite=Lax; HttpOnly' % sid)
        CURRENT_SID.sid = sid
        return sid

    def _send(self, code: int, body: bytes, ctype: str,
              extra: dict | None = None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        if getattr(self, '_set_cookie', None):
            self.send_header('Set-Cookie', self._set_cookie)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'),
                   'application/json; charset=utf-8')

    def _read_json(self) -> dict:
        n = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(min(n, MAX_BODY))
        return json.loads(raw.decode('utf-8'))

    def log_message(self, fmt, *args):
        pass  # 安静模式

    # ---------- GET ----------
    def do_GET(self):
        self._ensure_session()
        path = urlparse(self.path).path
        if 'restore' in parse_qs(urlparse(self.path).query):
            self._restore_legacy_state()
        if path in ('/', '/index.html'):
            with open(os.path.join(HERE, 'index.html'), 'rb') as f:
                self._send(200, f.read(), 'text/html; charset=utf-8')
        elif path == '/api/state':
            self.api_state()
        elif path == '/api/suggestions':
            self.api_get_suggestions()
        elif path == '/api/progress':
            self.api_progress()
        elif path == '/api/export':
            q = parse_qs(urlparse(self.path).query)
            self.api_export((q.get('kind') or [''])[0])
        else:
            self._json({'error': 'not found'}, 404)

    # ---------- POST ----------
    def do_POST(self):
        self._ensure_session()
        path = urlparse(self.path).path
        try:
            data = self._read_json()
        except Exception as e:
            self._json({'error': '请求体解析失败: %s' % e}, 400)
            return
        routes = {
            '/api/paper': self.api_paper,
            '/api/paper_text': self.api_paper_text,
            '/api/library': self.api_library,
            '/api/library_text': self.api_library_text,
            '/api/clear_library': self.api_clear_library,
            '/api/settings': self.api_settings,
            '/api/generate': self.api_generate,
            '/api/choose': self.api_choose,
            '/api/auto_fill': self.api_auto_fill,
            '/api/example': self.api_example,
        }
        fn = routes.get(path)
        if fn is None:
            self._json({'error': 'not found'}, 404)
            return
        try:
            # 锁按会话分开：A 用户生成时 B 用户不受影响
            with session_lock(CURRENT_SID.sid):
                fn(data)
            cleanup_expired_sessions()
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._json({'error': str(e)}, 500)

    # ---------- API 实现 ----------
    def _restore_legacy_state(self):
        """升级多人版前用 ?restore=1 一次性找回旧单人版的数据（state.pkl）"""
        legacy = os.path.join(_WORKDIR, 'state.pkl')
        if not os.path.exists(legacy):
            return
        if STATE.get('sentences') or STATE.get('library'):
            return                          # 当前会话已有内容，不覆盖
        try:
            with open(legacy, 'rb') as f:
                data = pickle.load(f)
            if isinstance(data, dict) and 'sentences' in data:
                sid = CURRENT_SID.sid
                data.setdefault('suggestions', [])
                data.setdefault('chosen', {})
                data.setdefault('ref_pool', {})
                SESSIONS[sid] = data
                CURRENT_SID.sid = sid
                save_state()
                os.remove(legacy)           # 只恢复一次，避免误覆盖
                print('已恢复旧单人版数据：', data.get('paper_name') or '（无论文）')
        except Exception as e:
            print('旧数据恢复失败（忽略）：', e)

    def api_state(self):
        s = STATE
        self._json({
            'paper_name': s['paper_name'],
            'paper_ready': bool(s['sentences']),
            'n_sentences': len(s['sentences']),
            'n_need': sum(1 for x in s['sentences'] if x.need),
            'n_lib': len(s['library']),
            'original_docx': s['original_docx'] is not None,
            'style': s['style'],
            'custom_template': s['custom_template'],
            'has_suggestions': bool(s['suggestions']),
            'n_chosen': len(s['chosen']),
        })

    def api_paper(self, d):
        name = d.get('filename') or 'paper'
        raw = dec(d['data_b64'])
        if name.lower().endswith('.docx'):
            STATE['original_docx'] = raw
            from docx import Document
            doc = Document(io.BytesIO(raw))
            STATE['sentences'] = core.split_sentences_in_docx(doc)
        else:
            STATE['original_docx'] = None
            text = core.extract_text(name, raw)
            STATE['sentences'] = core.split_sentences(text)
        STATE['paper_name'] = name
        STATE['suggestions'] = []
        STATE['chosen'] = {}
        STATE['ref_pool'] = {}
        save_state()
        self._json(self._paper_summary())

    def api_paper_text(self, d):
        text = (d.get('text') or '').strip()
        if not text:
            self._json({'error': '内容为空'}, 400)
            return
        STATE['original_docx'] = None
        STATE['sentences'] = core.split_sentences(text)
        STATE['paper_name'] = '粘贴的论文'
        STATE['suggestions'] = []
        STATE['chosen'] = {}
        STATE['ref_pool'] = {}
        save_state()
        self._json(self._paper_summary())

    def _paper_summary(self):
        sents = STATE['sentences']
        need = [x for x in sents if x.need]
        return {
            'ok': True,
            'n_sentences': len(sents),
            'n_need': len(need),
            'need_preview': [{'index': x.index, 'text': x.text[:120]}
                             for x in need[:8]],
            'original_docx': STATE['original_docx'] is not None,
        }

    def api_library(self, d):
        name = d.get('filename') or 'library'
        raw = dec(d['data_b64'])
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            text = raw.decode('gbk', errors='replace')
        refs = core.parse_library(name, text)
        keys = {r.key for r in STATE['library']}
        added = 0
        for r in refs:
            if r.key in keys:
                r.key = r.key + '_%d' % added
            STATE['library'].append(r)
            keys.add(r.key)
            added += 1
        save_state()
        self._json({'ok': True, 'added': added, 'total': len(STATE['library'])})

    def api_library_text(self, d):
        text = (d.get('text') or '').strip()
        if not text:
            self._json({'error': '内容为空'}, 400)
            return
        refs = core.parse_library('pasted.bib', text)
        STATE['library'].extend(refs)
        save_state()
        self._json({'ok': True, 'added': len(refs),
                    'total': len(STATE['library'])})

    def api_clear_library(self, d):
        n = len(STATE['library'])
        STATE['library'] = []
        save_state()
        self._json({'ok': True, 'removed': n})

    def api_settings(self, d):
        style = d.get('style', STATE['style'])
        if style not in ('gb7714', 'apa', 'custom'):
            self._json({'error': '未知格式'}, 400)
            return
        tpl = (d.get('custom_template') or '').strip()
        if style == 'custom':
            ok, msg = core.validate_template(tpl)
            if not ok:
                self._json({'error': '模板有误：' + msg}, 400)
                return
            STATE['custom_template'] = tpl
        STATE['style'] = style
        if 'topn' in d:
            STATE['topn'] = max(1, min(int(d['topn']), 8))
        if 'use_online' in d:
            STATE['use_online'] = bool(d['use_online'])
        if 'api_key' in d:
            STATE['api_key'] = (d.get('api_key') or '').strip()
            STATE['base_url'] = (d.get('base_url') or
                                 'https://api.deepseek.com').strip()
            STATE['model'] = (d.get('model') or 'deepseek-chat').strip()
        save_state()
        preview = core.format_reference(SAMPLE_REF, style,
                                        STATE['custom_template'])
        self._json({'ok': True, 'preview': preview})

    def api_generate(self, d):
        if not STATE['sentences']:
            self._json({'error': '请先上传论文（第 1 步）'}, 400)
            return
        if not STATE['library'] and not STATE['use_online']:
            self._json({'error': '目前没有文献库，也没有勾选"联网检索"，'
                        '没有文献可匹配。请在上面的设置里勾选'
                        '"联网检索"后，再点一次生成。'}, 400)
            return

        sid = CURRENT_SID.sid

        def progress(done, total):
            p = PROG.setdefault(sid, {})
            p.update(done=done, total=total, running=True)

        PROG[sid] = {'running': True, 'done': 0, 'total': 0}
        try:
            STATE['suggestions'] = core.build_suggestions(
                STATE['sentences'], STATE['library'],
                topn=STATE['topn'], use_online=STATE['use_online'],
                api_key=STATE.get('api_key', ''),
                base_url=STATE.get('base_url', ''),
                model=STATE.get('model', 'deepseek-chat'),
                progress_cb=progress)
        finally:
            PROG[sid]['running'] = False
        STATE['chosen'] = {}
        STATE['ref_pool'] = {}
        style = STATE['style']
        out = self._serialize_suggestions(style)
        save_state()
        self._json({'ok': True, 'suggestions': out,
                    'style': style,
                    'apa_mode': style == 'apa'})

    def _serialize_suggestions(self, style: str) -> list:
        """把 STATE['suggestions'] 转成给前端的 JSON（同时充实 ref_pool）"""
        out = []
        for item in STATE['suggestions']:
            s = item['sentence']
            cands = []
            for c in item['candidates']:
                r = c['ref']
                STATE['ref_pool'][r.key] = r
                cands.append({
                    'key': r.key,
                    'fmt': core.format_reference(r, style,
                                                 STATE['custom_template']),
                    'title': r.title, 'year': r.year, 'source': r.source,
                    'score': str(c['score']), 'level': c['level'],
                    'reason': c.get('reason', ''),
                    'cited': getattr(r, 'cited', ''),
                    'url': getattr(r, 'url', '') or
                           ('https://doi.org/' + r.doi if r.doi else ''),
                })
            out.append({
                'index': s.index, 'text': s.text, 'reason': s.reason,
                'candidates': cands,
            })
        return out

    def _chosen_refs_payload(self, style: str) -> dict:
        """当前已选文献的展示信息（含不在候选列表里的『当前引用』）"""
        refs = {}
        for r in STATE['chosen'].values():
            k = getattr(r, 'key', None)
            if not k or k in refs:
                continue
            refs[k] = {
                'key': k,
                'fmt': core.format_reference(r, style, STATE['custom_template']),
                'title': r.title, 'source': r.source,
                'cited': getattr(r, 'cited', ''),
                'url': getattr(r, 'url', '') or
                       ('https://doi.org/' + r.doi if r.doi else ''),
            }
        return refs

    def api_get_suggestions(self):
        """刷新页面后恢复上次生成的建议与挑选结果，不必重新检索"""
        if not STATE['suggestions']:
            self._json({'ok': True, 'suggestions': [], 'choices': {},
                        'chosen_refs': {},
                        'style': STATE['style'],
                        'apa_mode': STATE['style'] == 'apa'})
            return
        sug = self._serialize_suggestions(STATE['style'])
        # 把"每句选了哪篇"也一并交给前端，刷新页面后选择不丢失；
        # 没有出现在 choices 里的句子就是"本句不引用"。
        choices = {str(i): r.key for i, r in STATE['chosen'].items()
                   if getattr(r, 'key', None) in STATE['ref_pool']}
        # 智能分配可能把某篇文献复用到别的句子，那篇文献不一定在
        # 该句的候选列表里。把这些文献的完整信息也交给前端，
        # 前端就能显示"当前引用"并允许取消，而不是只显示一个空圆点。
        self._json({'ok': True,
                    'suggestions': sug,
                    'choices': choices,
                    'chosen_refs': self._chosen_refs_payload(STATE['style']),
                    'style': STATE['style'],
                    'apa_mode': STATE['style'] == 'apa'})

    def api_auto_fill(self, d):
        """按目标文献总数智能分配：优先复用已选文献，超出配额后
        只复用与句子最相关的已选文献，保证总数不超过目标值。"""
        if not STATE['suggestions']:
            self._json({'error': '请先生成引用建议'}, 400)
            return
        try:
            target = int(d.get('target') or 0)
        except (TypeError, ValueError):
            target = 0
        target = max(0, target)

        style = STATE['style']
        # 先把候选充实进 ref_pool（便于复用）
        self._serialize_suggestions(style)

        chosen: dict = {}
        used_refs: list = []          # 保持首次使用的顺序
        used_keys = set()
        n_cited = 0

        for item in STATE['suggestions']:
            s = item['sentence']
            cands = [c['ref'] for c in item['candidates'] if c['ref'].title]
            if not cands:
                continue

            pick = None
            # 1) 已选过的文献里有候选 → 直接复用（不占新配额）
            for r in cands:
                if r.key in used_keys:
                    pick = r
                    break
            # 2) 还没用到目标数量 → 引入新文献
            if pick is None:
                if not target or len(used_keys) < target:
                    pick = cands[0]
                else:
                    # 3) 配额已满：从已选文献里挑与句子最相关的一条
                    best, best_score = None, 0.0
                    if used_refs:
                        bm = core.BM25([r.search_text() for r in used_refs])
                        scores = bm.score(s.text)
                        best_score = max(scores) if scores else 0.0
                        best = used_refs[scores.index(best_score)] \
                            if best_score > 0 else None
                    pick = best
            if pick is not None:
                chosen[s.index] = pick
                n_cited += 1
                if pick.key not in used_keys:
                    used_refs.append(pick)
                    used_keys.add(pick.key)

        STATE['chosen'] = chosen
        save_state()
        self._json({'ok': True, 'n_chosen': n_cited,
                    'n_unique': len(used_keys),
                    'target': target,
                    'choices': {str(i): r.key for i, r in chosen.items()},
                    'chosen_refs': self._chosen_refs_payload(style)})

    def api_choose(self, d):
        choices = d.get('choices') or {}
        chosen = {}
        for k, v in choices.items():
            idx = int(k)
            if v and v in STATE['ref_pool']:
                chosen[idx] = STATE['ref_pool'][v]
        STATE['chosen'] = chosen
        save_state()
        n_unique = len({r.key for r in chosen.values()})
        self._json({'ok': True, 'n_chosen': len(chosen),
                    'n_unique': n_unique})

    def api_example(self, d):
        """一键载入示例论文 / 示例文献库"""
        which = d.get('which')
        exdir = os.path.join(HERE, 'examples')
        if which == 'paper':
            fn = os.path.join(exdir, '示例论文.txt')
            with open(fn, 'rb') as f:
                raw = f.read()
            STATE['original_docx'] = None
            STATE['sentences'] = core.split_sentences(
                raw.decode('utf-8-sig', errors='replace'))
            STATE['paper_name'] = '示例论文'
            STATE['suggestions'] = []
            STATE['chosen'] = {}
            STATE['ref_pool'] = {}
            save_state()
            self._json(self._paper_summary())
        elif which == 'library':
            fn = os.path.join(exdir, '示例文献库.bib')
            with open(fn, 'rb') as f:
                text = f.read().decode('utf-8-sig', errors='replace')
            refs = core.parse_bibtex(text)
            keys = {r.key for r in STATE['library']}
            added = 0
            for r in refs:
                if r.key in keys:
                    r.key = r.key + '_ex'
                STATE['library'].append(r)
                keys.add(r.key)
                added += 1
            save_state()
            self._json({'ok': True, 'added': added,
                        'total': len(STATE['library'])})
        else:
            self._json({'error': '未知示例'}, 400)

    def api_export(self, kind):
        with session_lock(CURRENT_SID.sid):
            if not STATE['sentences']:
                self._json({'error': '请先上传论文并生成建议'}, 400)
                return
            style = STATE['style']
            tpl = STATE['custom_template']
            sents = STATE['sentences']
            chosen = dict(STATE['chosen'])
            safe = re.sub(r'[^\w\u4e00-\u9fff-]', '_', STATE['paper_name']
                          or '论文')
            if kind == 'inline':
                if not STATE['original_docx']:
                    self._json({'error': '原始论文不是 Word 文件，'
                                '请改用"通用版 Word"导出'}, 400)
                    return
                data = core.insert_citations_in_docx(
                    STATE['original_docx'], sents, chosen, style, tpl)
                fname = safe + '_已插入引用.docx'
                ctype = ('application/vnd.openxmlformats-officedocument.'
                         'wordprocessingml.document')
            elif kind == 'new':
                body, ref_lines = core.render_result(sents, chosen, style, tpl)
                data = core.to_docx(body, ref_lines)
                fname = safe + '_引用版.docx'
                ctype = ('application/vnd.openxmlformats-officedocument.'
                         'wordprocessingml.document')
            elif kind == 'txt':
                body, ref_lines = core.render_result(sents, chosen, style, tpl)
                text = body + '\n\n\n参考文献\n\n' + '\n'.join(ref_lines)
                data = text.encode('utf-8-sig')
                fname = safe + '_引用版.txt'
                ctype = 'text/plain; charset=utf-8'
            else:
                self._json({'error': '未知导出类型'}, 400)
                return
        from urllib.parse import quote
        self._send(200, data, ctype,
                   {'Content-Disposition':
                    "attachment; filename*=UTF-8''" + quote(fname)})


def main():
    load_all_sessions()
    deployed = bool(os.environ.get('PORT'))    # 云平台部署模式
    url = 'http://localhost:%d' % PORT
    print('=' * 50)
    print('论文引用小助手已启动：%s' % url)
    print('请保持本窗口开着，关闭窗口即退出工具。')
    print('=' * 50)
    if not deployed:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # 部署模式监听所有网卡；本地模式只监听本机更安全
    srv = ThreadingHTTPServer(('0.0.0.0' if deployed else '127.0.0.1', PORT),
                              Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n已退出。')


if __name__ == '__main__':
    main()
