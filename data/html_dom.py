"""data.html_dom — 标准库容错 HTML 树 (无第三方依赖)

用途: 替代「find + 固定窗口切片 / 字面量正则」的页面解析, 让调用方能定位到
具体节点或缺失的具体属性, 而不是结构稍变就静默返回 {}。

设计要点:
- 仅用 html.parser.HTMLParser (Python 标准库), 不引入 bs4/lxml 硬依赖
- 容错: 未闭合标签/错配结束标签/无值属性(如 `<td width="58"row="1">`) 均可解析
- 永不抛异常: 输入异常/超长时返回 None, 由调用方按「结构不可解析」记录
- 只负责建树与查找, 不做任何字段推断
"""
from __future__ import annotations

from html.parser import HTMLParser

MAX_HTML_SIZE = 8 * 1024 * 1024   # 8MB, 超过视为异常页面, 返回 None
MAX_DEPTH = 256                   # 嵌套深度上限, 防止病态页面耗尽内存
MAX_NODES = 300000                # 节点数上限

_VOID_TAGS = frozenset({
    'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link',
    'meta', 'param', 'source', 'track', 'wbr',
})


class Node:
    """极简 DOM 节点。文本节点 tag=None, 文本存于 data。"""
    __slots__ = ('tag', 'attrs', 'children', 'parent', 'data')

    def __init__(self, tag=None, attrs=None, parent=None, data=''):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent
        self.data = data

    def get(self, name, default=None):
        return self.attrs.get(name, default)

    def has_class(self, name):
        return name in (self.attrs.get('class') or '').split()

    def __repr__(self):
        if self.tag is None:
            return f'<text {self.data[:20]!r}>'
        return f'<{self.tag} {self.attrs}>'


class _Builder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node('#document', {}, None)
        self.stack = [self.root]
        self.count = 0
        self.bad_close = 0

    def _add_node(self, node):
        self.stack[-1].children.append(node)
        self.count += 1
        return node

    def handle_starttag(self, tag, attrs):
        tag = (tag or '').lower()
        if not tag:
            return
        attrs_map = {}
        for k, v in attrs:
            if not k:
                continue
            k = k.lower()
            # 同一属性重复出现时保留第一个非空值
            if k in attrs_map and v in (None, ''):
                continue
            attrs_map[k] = '' if v is None else v
        node = self._add_node(Node(tag, attrs_map, self.stack[-1]))
        if tag not in _VOID_TAGS and len(self.stack) < MAX_DEPTH and self.count < MAX_NODES:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        tag = (tag or '').lower()
        if not tag:
            return
        attrs_map = {(k or '').lower(): ('' if v is None else v) for k, v in attrs if k}
        self._add_node(Node(tag, attrs_map, self.stack[-1]))

    def handle_endtag(self, tag):
        tag = (tag or '').lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return
        self.bad_close += 1

    def handle_data(self, data):
        if not data:
            return
        if len(self.stack) == 1:
            return
        self._add_node(Node(None, None, self.stack[-1], data))


def parse_html(text):
    """把 HTML 文本解析为 Node 树。失败返回 None (不抛异常)。"""
    if not text or not isinstance(text, str):
        return None
    if len(text) > MAX_HTML_SIZE:
        return None
    builder = _Builder()
    try:
        builder.feed(text)
        builder.close()
    except Exception:
        return None
    return builder.root


def iter_nodes(root):
    """深度优先遍历所有元素节点 (跳过文本节点)"""
    if root is None:
        return
    stack = [root]
    while stack:
        node = stack.pop()
        if node.tag is not None and node.tag != '#document':
            yield node
        for child in reversed(node.children):
            if child.tag is not None:
                stack.append(child)


def _attr_match(node, attrs):
    for k, v in attrs.items():
        if node.attrs.get(k.lower()) != v:
            return False
    return True


def find_all(root, tag=None, attrs=None, cls=None, limit=None):
    """查找所有匹配节点。tag 大小写不敏感; attrs 为子集精确匹配; cls 匹配 class 中的一个词。"""
    if root is None:
        return []
    tag = tag.lower() if tag else None
    out = []
    for node in iter_nodes(root):
        if tag is not None and node.tag != tag:
            continue
        if attrs and not _attr_match(node, attrs):
            continue
        if cls is not None and not node.has_class(cls):
            continue
        out.append(node)
        if limit is not None and len(out) >= limit:
            break
    return out


def find_first(root, tag=None, attrs=None, cls=None):
    res = find_all(root, tag=tag, attrs=attrs, cls=cls, limit=1)
    return res[0] if res else None


def child_nodes(node, tag=None):
    """只取直接子元素 (用于按列位置取 td, 不受嵌套表格干扰)"""
    if node is None:
        return []
    tag = tag.lower() if tag else None
    return [c for c in node.children if c.tag is not None and (tag is None or c.tag == tag)]


def text_of(node, collapse=True):
    """节点文本 (含后代)。collapse=True 时折叠空白并把 &nbsp; 归一为空格。"""
    if node is None:
        return ''
    parts = []
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.tag is None:
            parts.append(cur.data)
        else:
            for child in reversed(cur.children):
                stack.append(child)
    text = ''.join(parts)
    if collapse:
        text = text.replace('\xa0', ' ')
        text = ' '.join(text.split())
    return text.strip()


def closest(node, tag):
    """向上查找最近的指定祖先 (含自身)"""
    tag = tag.lower()
    cur = node
    while cur is not None:
        if cur.tag == tag:
            return cur
        cur = cur.parent
    return None
