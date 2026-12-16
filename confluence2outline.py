#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
confluence2outline.py
Confluence(Cloud/Server) "HTML 내보내기" zip을 Outline(셀프호스팅)으로 이관한다.

동작 순서
  1) zip 압축 해제(한글 파일명 인코딩 보정) → index.html에서 페이지 트리 파싱
  2) [1차] 트리 순서대로(부모 먼저) 빈 문서를 생성해 문서 ID/URL 확보
  3) [2차] 페이지마다 이미지·첨부 업로드 → HTML을 Outline Markdown으로 변환
           (내부 링크는 1차에서 얻은 Outline URL로 치환) → documents.update

필요 패키지: pip install requests beautifulsoup4
"""
import argparse
import hashlib
import json
import mimetypes
import os
import re
import sys
import time
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

try:
    import requests
    from bs4 import BeautifulSoup, NavigableString, Tag, Comment
except ImportError:
    sys.exit("필요 패키지가 없습니다:  pip install requests beautifulsoup4")


# ─────────────────────────────────────────────────────────────
# 1. 내보내기 파일 준비
# ─────────────────────────────────────────────────────────────
def _decode_zip_name(info):
    """UTF-8 플래그가 없는 zip 항목의 한글 파일명을 복원한다."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    raw = name.encode("cp437", errors="replace")
    for enc in ("utf-8", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return name


def extract_export(src: Path, workdir: Path) -> Path:
    """zip이면 workdir에 풀고, index.html이 있는 스페이스 폴더 경로를 돌려준다."""
    if src.is_dir():
        root = src
    else:
        root = workdir / src.stem
        if not root.exists():
            with zipfile.ZipFile(src) as z:
                for info in z.infolist():
                    name = _decode_zip_name(info).lstrip("/\\")
                    if not name or ".." in Path(name).parts:
                        continue
                    target = root / name
                    if name.endswith("/"):
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(info))
    hits = sorted(root.rglob("index.html"), key=lambda p: len(p.parts))
    if not hits:
        sys.exit(f"index.html을 찾지 못했습니다: {root}")
    return hits[0].parent


# ─────────────────────────────────────────────────────────────
# 2. 페이지 트리
# ─────────────────────────────────────────────────────────────
class Page:
    def __init__(self, file, title, children=None):
        self.file = file            # 예: "7045352.html"
        self.title = title
        self.children = children or []

    @property
    def page_id(self):
        m = re.search(r"(\d+)\.html$", self.file)
        return m.group(1) if m else None


def parse_tree(space_dir: Path):
    soup = BeautifulSoup((space_dir / "index.html").read_text(encoding="utf-8"), "html.parser")
    section = None
    for h2 in soup.find_all("h2"):
        if "Available Pages" in h2.get_text() or "사용 가능한 페이지" in h2.get_text():
            section = h2.find_parent("div", class_="pageSection")
            break
    if section is None:
        sys.exit("index.html에서 페이지 목록(Available Pages)을 찾지 못했습니다.")

    def walk(ul):
        pages = []
        for li in ul.find_all("li", recursive=False):
            a = li.find("a", recursive=False)
            if not a or not a.get("href"):
                continue
            kids = []
            for sub in li.find_all("ul", recursive=False):
                kids += walk(sub)
            pages.append(Page(a["href"], a.get_text(strip=True), kids))
        return pages

    roots = []
    for ul in section.find_all("ul", recursive=False):
        roots += walk(ul)

    # 트리에 없는 HTML(고아 페이지)도 빠짐없이 루트에 추가
    listed = set()

    def collect(ps):
        for p in ps:
            listed.add(p.file)
            collect(p.children)
    collect(roots)
    for f in sorted(space_dir.glob("*.html")):
        if f.name != "index.html" and f.name not in listed:
            title = page_title(f)
            roots.append(Page(f.name, title))
    return roots


def page_title(path: Path):
    s = path.read_text(encoding="utf-8")
    m = re.search(r"<title>(.*?)</title>", s, re.S)
    t = BeautifulSoup(m.group(1), "html.parser").get_text().strip() if m else path.stem
    return t.split(" : ", 1)[1] if " : " in t else t


def flatten(pages):
    for p in pages:
        yield p
        yield from flatten(p.children)


# ─────────────────────────────────────────────────────────────
# 3. HTML → Outline Markdown 변환
# ─────────────────────────────────────────────────────────────
NOTICE_MAP = {
    "information": "info", "info": "info", "note": "warning",
    "warning": "warning", "tip": "tip", "success": "success",
}
DROP_CLASSES = {"recently-updated", "hidden", "plugin-contributors", "roadmap-macro-view",
                "placeholder-inline-tasks", "aui-icon", "confluence-information-macro-icon"}
INLINE_TAGS = {"a", "b", "strong", "i", "em", "code", "span", "u", "s", "del", "strike",
               "sup", "sub", "font", "img", "br", "time", "small", "big", "label", "abbr", "mark"}

MD_ESCAPE = re.compile(r"([\\`*_\[\]])")


def esc(text):
    return MD_ESCAPE.sub(r"\\\1", text)


FILENAME_RE = re.compile(r"^[^/\\]+\.[A-Za-z0-9]{1,8}$")


def original_name(tag):
    """첨부를 가리키는 a/img 태그에서 Confluence 원래 파일명을 찾는다."""
    for attr in ("data-linked-resource-default-alias", "data-filename"):   # 본문 첨부 / 첨부파일 매크로 표
        v = tag.get(attr)
        if v and v.strip():
            return v.split("?", 1)[0].strip()
    for attr in ("data-file-src", "data-image-src", "data-src"):
        v = tag.get(attr) or ""
        m = re.search(r"/download/(?:attachments|thumbnails)/\d+/([^/?#]+)", v)
        if m:
            return unquote(m.group(1)).strip()
    if tag.name == "a":
        label = " ".join(tag.get_text(" ", strip=True).split())
        if label and FILENAME_RE.match(label) and not re.fullmatch(r"\d+\.\w+", label):
            return label
        title = (tag.get("title") or "").strip()
        if title and FILENAME_RE.match(title):
            return title
    return None


REFERENCED = set()          # 어느 페이지에서든 링크/이미지로 참조된 첨부 경로


def build_name_map(space_dir: Path):
    """모든 페이지를 훑어 '첨부 실제 경로 → 원래 파일명' 표를 만든다
    (내보내기 파일은 attachments/<페이지ID>/<첨부ID>.확장자 로 저장되어 이름이 사라지므로)."""
    names = {}
    root = space_dir.resolve()
    for f in space_dir.glob("*.html"):
        soup = BeautifulSoup(f.read_text(encoding="utf-8"), "html.parser")
        for tag in soup.find_all(["a", "img"]):
            ref = tag.get("href") if tag.name == "a" else tag.get("src")
            if not ref or not ref.startswith("attachments/"):
                continue
            full = (space_dir / unquote(ref.split("?", 1)[0])).resolve()
            try:
                full.relative_to(root)
            except ValueError:
                continue
            REFERENCED.add(str(full))
            name = original_name(tag)
            if name and str(full) not in names:
                names[str(full)] = name
    return names


_HASH = {}


def file_hash(path):
    path = str(Path(path).resolve())
    if path not in _HASH:
        h = hashlib.md5()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        _HASH[path] = h.hexdigest()
    return _HASH[path]


def attachment_md(name, url, local):
    """Outline 첨부 카드 형식: [파일명 크기(바이트)](/api/attachments.redirect?id=...)
    - 링크 텍스트의 마지막 단어를 크기로 읽으므로 반드시 바이트 숫자로 끝나야 함
    - 백슬래시 이스케이프가 있으면 텍스트가 쪼개져 파일명이 잘리므로 쓰지 않음"""
    clean = re.sub(r"[\[\]`\\]", "_", name).replace("\n", " ").strip() or "file"
    if url.startswith("/api/attachments.redirect") or "/api/files.get" in url:
        size = Path(local).stat().st_size if local and Path(local).exists() else 0
        return f"[{clean} {size}]({url})"
    return f"[{esc(name)}]({url})"                   # dry-run 등 로컬 경로


def classes(tag):
    return set(tag.get("class") or [])


class Converter:
    """페이지 하나의 본문(div#main-content)을 Outline Markdown으로 바꾼다."""

    def __init__(self, space_dir, page, ctx):
        self.space_dir = space_dir
        self.page = page
        self.ctx = ctx                    # resolve_link(), resolve_file(), opts
        self.used_files = set()

    # ---------- 진입점 ----------
    def convert(self):
        html = (self.space_dir / self.page.file).read_text(encoding="utf-8")
        soup = BeautifulSoup(html, "html.parser")
        for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
            c.extract()
        body = soup.find("div", id="main-content") or soup.body
        out = []
        if self.ctx.opts.meta:
            meta = soup.find("div", class_="page-metadata")
            if meta:
                txt = " ".join(meta.get_text(" ", strip=True).split())
                if txt:
                    out.append(f"*원본: Confluence · {esc(txt)}*")
        md = self.blocks(body)
        if md.strip():
            out.append(md.strip())
        extra = self.unreferenced_attachments()
        if extra:
            out.append(extra)
        text = "\n\n".join(out).strip() + "\n"
        return re.sub(r"\n{3,}", "\n\n", text)

    # ---------- 블록 ----------
    def blocks(self, node):
        parts, inline_buf = [], []

        def flush():
            s = self.clean_inline("".join(inline_buf))
            inline_buf.clear()
            if s:
                parts.append(self.fix_line_start(s))

        for ch in node.children:
            if isinstance(ch, NavigableString):
                inline_buf.append(self.text(ch))
                continue
            if not isinstance(ch, Tag) or self.dropped(ch):
                continue
            if self.is_inline(ch):
                inline_buf.append(self.inline(ch))
                continue
            flush()
            b = self.block(ch)
            if b and b.strip():
                parts.append(b.rstrip())
        flush()
        return "\n\n".join(parts)

    def is_inline(self, tag):
        if tag.name not in INLINE_TAGS:
            return False
        c = classes(tag)
        # 이미지 래퍼/첨부 파일은 블록으로 처리
        if "confluence-embedded-file-wrapper" in c and not tag.find_parent("p"):
            return False
        return True

    def dropped(self, tag):
        if tag.name in ("script", "style", "input", "noscript"):
            return True
        return bool(classes(tag) & DROP_CLASSES)

    def block(self, tag):
        name, c = tag.name, classes(tag)
        if re.fullmatch(r"h[1-6]", name):
            level = int(name[1])
            return "#" * level + " " + self.inline_children(tag).strip()
        if name == "p":
            if "media-group" in c:
                items = [self.inline(x) for x in tag.find_all("a", class_="confluence-embedded-file")]
                items += [self.image(x) for x in tag.find_all("img") if not x.find_parent("a")]
                return "\n\n".join(i.strip() for i in items if i.strip())
            text = self.clean_inline(self.inline_children(tag))
            if text in ("Image Removed", "Image Added", "\\"):
                return ""
            return self.fix_line_start(text)
        if name in ("ul", "ol"):
            if "inline-task-list" in c:
                return self.tasks(tag)
            return self.list_(tag, ordered=(name == "ol"))
        if name == "pre":
            return self.fence(tag.get_text(), self.code_lang(tag))
        if name == "blockquote":
            inner = self.blocks(tag)
            return "\n".join("> " + l if l else ">" for l in inner.splitlines())
        if name == "hr":
            return "---"
        if name == "table":
            return self.table(tag)
        if name == "div" and "code" in c and "panel" in c:
            pre = tag.find("pre")
            return self.fence(pre.get_text() if pre else tag.get_text(), self.code_lang(pre))
        if name == "div" and "confluence-information-macro" in c:
            kind = "info"
            for k in c:
                if k.startswith("confluence-information-macro-") and k[29:] in NOTICE_MAP:
                    kind = NOTICE_MAP[k[29:]]
            body = tag.find("div", class_="confluence-information-macro-body") or tag
            return self.notice(kind, self.blocks(body))
        if name == "div" and "panel" in c:
            content = tag.find("div", class_="panelContent") or tag
            header = tag.find("div", class_="panelHeader")
            inner = self.blocks(content)
            if header:
                inner = f"**{esc(header.get_text(' ', strip=True))}**\n\n" + inner
            return self.notice("info", inner)
        if name == "span" and "confluence-embedded-file-wrapper" in c:
            return self.inline(tag)
        if name in ("dl",):
            return self.blocks(tag)
        # div, section, 기타 컨테이너
        return self.blocks(tag)

    def notice(self, kind, inner):
        inner = inner.strip()
        if not inner:
            return ""
        return f":::{kind}\n{inner}\n:::"

    def fence(self, code, lang):
        code = code.replace("\r\n", "\n").replace("\xa0", " ").rstrip()
        code = "\n".join(l.rstrip() for l in code.split("\n"))
        tick = "```"
        while tick in code:
            tick += "`"
        return f"{tick}{lang}\n{code}\n{tick}"

    def code_lang(self, pre):
        if pre is None:
            return ""
        params = pre.get("data-syntaxhighlighter-params", "")
        m = re.search(r"brush:\s*([\w+#-]+)", params)
        brush = (m.group(1).lower() if m else "")
        lang = self.ctx.opts.lang_map.get(brush, brush)
        return lang or ""

    def list_(self, tag, ordered, depth=0):
        lines = []
        n = int(tag.get("start", 1)) if ordered else 0
        for li in tag.find_all("li", recursive=False):
            marker = f"{n}." if ordered else "-"
            n += 1
            lines.append(self.list_item(li, marker))
        return "\n".join(lines)

    def list_item(self, li, marker):
        pad = " " * (len(marker) + 1)
        body = self.blocks(li).strip() or " "
        out = []
        for i, l in enumerate(body.split("\n")):
            if i == 0:
                out.append(f"{marker} {l}")
            else:
                out.append(pad + l if l else "")
        return "\n".join(out)

    def tasks(self, tag):
        lines = []
        for li in tag.find_all("li", recursive=False):
            done = "checked" in classes(li)
            text = self.inline_children(li).strip()
            if text:
                lines.append(f"- [{'x' if done else ' '}] {text}")
        return "\n".join(lines)

    def table(self, tag):
        rows = []
        for tr in tag.find_all("tr"):
            if tr.find_parent("table") is not tag:
                continue
            cells = [c for c in tr.find_all(["th", "td"], recursive=False)]
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        width = max(len(r) for r in rows)
        # 1열 표(예: "코드 블럭" 제목 + 코드 셀)는 표를 풀어서 본문 블록으로 낸다
        if width == 1:
            parts = []
            for r in rows:
                c = r[0]
                inner = self.blocks(c).strip()
                if not inner:
                    continue
                if c.name == "th" and "\n" not in inner and not inner.startswith(("#", "```", ":::")):
                    inner = f"**{inner.strip('*')}**"
                parts.append(inner)
            return "\n\n".join(parts)
        # rowspan/colspan을 펼쳐 격자로 맞춤 (병합된 칸은 빈 칸)
        grid, pending = [], {}
        for r in rows:
            line, col, cells = [], 0, list(r)
            while cells or col in pending:
                if col in pending:
                    left = pending[col]
                    line.append("")
                    if left <= 1:
                        del pending[col]
                    else:
                        pending[col] = left - 1
                    col += 1
                    continue
                c = cells.pop(0)
                span = int(c.get("colspan", 1) or 1) if str(c.get("colspan", "1")).isdigit() else 1
                rspan = int(c.get("rowspan", 1) or 1) if str(c.get("rowspan", "1")).isdigit() else 1
                line.append(self.cell(c))
                if rspan > 1:
                    pending[col] = rspan - 1
                for k in range(1, span):
                    line.append("")
                    if rspan > 1:
                        pending[col + k] = rspan - 1
                col += span
            grid.append(line)
        width = max(len(l) for l in grid)
        md_rows = []
        for vals in grid:
            vals = vals + [""] * (width - len(vals))
            md_rows.append("| " + " | ".join(vals) + " |")
        header_is_th = all(c.name == "th" for c in rows[0])
        if not header_is_th:
            md_rows.insert(0, "| " + " | ".join([" "] * width) + " |")
        md_rows.insert(1, "|" + "|".join([" --- "] * width) + "|")
        return "\n".join(md_rows)

    def cell(self, td, top=True):
        # 표 칸은 한 줄만 허용 → 블록 내용을 한 줄로 평탄화
        pieces = []
        for ch in td.children:
            if isinstance(ch, NavigableString):
                pieces.append(self.text(ch))
            elif isinstance(ch, Tag) and not self.dropped(ch):
                if ch.name == "pre" or ("code" in classes(ch) and "panel" in classes(ch)):
                    code = " ".join(ch.get_text().split())
                    pieces.append(f" `{code.replace('`', '')}` ")
                elif ch.name in ("ul", "ol"):
                    items = [self.inline_children(li).strip() for li in ch.find_all("li", recursive=False)]
                    pieces.append(" " + " · ".join(i for i in items if i) + " ")
                elif self.is_inline(ch):
                    pieces.append(self.inline(ch))
                else:
                    pieces.append(" " + self.cell(ch, top=False) + " ")
        s = " ".join("".join(pieces).split())
        return s.replace("|", "\\|") if top else s

    # ---------- 인라인 ----------
    def text(self, s):
        t = str(s).replace("\xa0", " ")
        t = re.sub(r"\s+", " ", t)
        return esc(t)

    def inline_children(self, tag):
        out = []
        for ch in tag.children:
            if isinstance(ch, NavigableString):
                out.append(self.text(ch))
            elif isinstance(ch, Tag) and not self.dropped(ch):
                if self.is_inline(ch) or ch.name in ("p", "div"):
                    out.append(self.inline(ch) if self.is_inline(ch) else " " + self.inline_children(ch) + " ")
                elif ch.name in ("ul", "ol"):
                    # 인라인 맥락에 리스트가 오면 줄바꿈으로 이어 붙임
                    out.append("\\\n" + self.list_(ch, ch.name == "ol"))
                else:
                    out.append(" " + self.inline_children(ch) + " ")
        return re.sub(r"[ ]{2,}", " ", "".join(out))

    def wrap(self, mark, inner):
        stripped = inner.strip()
        if not stripped:
            return inner
        lead = " " if inner[:1].isspace() else ""
        trail = " " if inner[-1:].isspace() else ""
        return f"{lead}{mark}{stripped}{mark}{trail}"

    def inline(self, tag):
        name, c = tag.name, classes(tag)
        if name == "br":
            return "\\\n"
        if name in ("strong", "b"):
            return self.wrap("**", self.inline_children(tag))
        if name in ("em", "i"):
            return self.wrap("*", self.inline_children(tag))
        if name in ("s", "del", "strike"):
            return self.wrap("~~", self.inline_children(tag))
        if name == "code":
            code = tag.get_text().replace("`", "'")
            return f"`{code}`" if code.strip() else ""
        if name == "img":
            return self.image(tag)
        if name == "a":
            return self.link(tag)
        if name == "span" and "status-macro" in c:
            return f" **[{esc(tag.get_text(strip=True))}]** "
        if name == "time":
            return esc(tag.get("datetime") or tag.get_text(strip=True))
        if name == "span" and "confluence-embedded-file-wrapper" in c:
            return "".join(self.inline(x) if isinstance(x, Tag) else "" for x in tag.children)
        return self.inline_children(tag)

    def image(self, img):
        c = classes(img)
        if "emoticon" in c:
            fb = img.get("data-emoji-fallback") or ""
            if fb.startswith("\\u"):
                try:
                    fb = json.loads(f'"{fb}"')
                except Exception:
                    fb = ""
            return fb
        src = img.get("data-image-src") or img.get("src") or ""
        alt = img.get("alt") or ""
        if src.startswith("data:"):
            return ""
        if src.startswith(("http://", "https://")):
            if "/download/thumbnails/" in src or "/images/icons/" in src:
                return ""
            return f"![{esc(alt)}]({src})"
        local = self.local_path(src)
        if not local:
            return f"*\\[이미지 없음: {esc(alt or src)}\\]*"
        name = self.attachment_name(img, local) or alt
        url = self.ctx.resolve_file(local, name, img.get("data-linked-resource-content-type"), self.page)
        self.used_files.add(local)
        if not url:
            return f"*\\[이미지 누락(크기 제한): {esc(name)}\\]*"
        size = ""
        w = img.get("width")
        if self.ctx.opts.keep_width and w and w.isdigit():
            size = f" ={w}x"
        return f"![{esc(alt or name)}]({url}{size})"

    def link(self, a):
        href = a.get("href") or ""
        c = classes(a)
        label = self.inline_children(a).strip()
        if "confluence-embedded-file" in c or "confluence-embedded-file-wrapper" in c:
            local = self.local_path(href)
            name = self.attachment_name(a, local) if local else (original_name(a) or href)
            if local:
                ctype = a.get("data-mime-type")
                url = self.ctx.resolve_file(local, name, ctype, self.page)
                self.used_files.add(local)
                if not url:
                    return f"*\\[첨부 누락(크기 제한): {esc(name)}\\]*"
                return attachment_md(name, url, local)
            return f"*\\[첨부 없음: {esc(name)}\\]*"
        if not href:
            return label
        if href.startswith("#"):
            return label                                 # 페이지 내부 앵커는 텍스트만
        if href.startswith("mailto:") and label.replace("\\", "") in (href[7:], ""):
            return label or esc(href[7:])       # 자동 링크된 user@host 표기는 일반 텍스트로
        if href.startswith(("http://", "https://", "mailto:")):
            return f"[{label or esc(href)}]({href})"
        target = href.split("#", 1)[0]
        if target.endswith(".html"):
            url = self.ctx.resolve_link(Path(target).name)
            if url:
                return f"[{label}]({url})"
            return label
        local = self.local_path(href)
        if local:
            fname = self.attachment_name(a, local)
            url = self.ctx.resolve_file(local, fname, None, self.page)
            self.used_files.add(local)
            if not url:
                return label or esc(Path(local).name)
            return attachment_md(fname, url, local)
        return label

    # ---------- 첨부 ----------
    def local_path(self, src):
        p = unquote(src.split("?", 1)[0])
        full = (self.space_dir / p)
        try:
            full = full.resolve()
            full.relative_to(self.space_dir.resolve())
        except Exception:
            return None
        return str(full) if full.is_file() else None

    def attachment_name(self, tag, local):
        """태그 속성 → 스페이스 전체 이름표 → 내보내기 파일명 순으로 원래 파일명을 고른다."""
        name = (original_name(tag) if tag is not None else None) \
            or self.ctx.names.get(str(Path(local).resolve()))
        if name:
            ext = Path(local).suffix
            if ext and not Path(name).suffix:
                name += ext
            return name
        return Path(local).name

    def unreferenced_attachments(self):
        pid = self.page.page_id
        if not pid or not self.ctx.opts.extra_attachments:
            return ""
        folder = self.space_dir / "attachments" / pid
        if not folder.is_dir():
            return ""
        lines = []
        if not hasattr(self.ctx, "ref_hashes"):
            with self.ctx.lock:
                if not hasattr(self.ctx, "ref_hashes"):
                    self.ctx.ref_hashes = {file_hash(r) for r in REFERENCED if Path(r).is_file()}
        seen = set()
        for f in sorted(folder.iterdir()):
            if f.is_file() and str(f.resolve()) not in self.used_files and str(f.resolve()) not in REFERENCED:
                h = file_hash(f)
                if h in self.ctx.ref_hashes or h in seen:
                    continue            # 본문 첨부와 내용이 같은 이전 버전 사본 → 생략
                seen.add(h)
                fname = self.attachment_name(None, str(f))
                url = self.ctx.resolve_file(str(f.resolve()), fname, None, self.page)
                lines.append(f"- {attachment_md(fname, url, str(f))}" if url
                             else f"- *{esc(fname)} — 첨부 누락(크기 제한)*")
        return "## 첨부파일\n\n" + "\n".join(lines) if lines else ""

    # ---------- 보정 ----------
    @staticmethod
    def clean_inline(s):
        """앞뒤 공백과 끝에 남은 줄바꿈(\\ + 개행) 제거."""
        s = s.strip()
        while s.endswith("\\"):
            s = s[:-1].rstrip()
        while s.startswith("\\\n"):
            s = s[2:].lstrip()
        return s

    @staticmethod
    def fix_line_start(s):
        """문단(및 줄바꿈 뒤) 첫 글자가 Markdown 문법으로 오인되지 않게 이스케이프."""
        def fix(seg):
            seg = re.sub(r"^(\s*)(#+)", lambda m: m.group(1) + "\\" + m.group(2), seg)
            seg = re.sub(r"^(\s*)([>+-])(\s|$)", r"\1\\\2\3", seg)
            seg = re.sub(r"^(\s*)(\d+)([.)])(\s|$)", r"\1\2\\\3\4", seg)
            seg = re.sub(r"^(\s*)(={3,}|-{3,})\s*$", lambda m: m.group(1) + "\\" + m.group(2), seg)
            return seg
        return "\\\n".join(fix(x) for x in s.split("\\\n"))


# ─────────────────────────────────────────────────────────────
# 4. Outline API
# ─────────────────────────────────────────────────────────────
class UploadTooLarge(Exception):
    pass


class Outline:
    def __init__(self, base, token, verify=True, delay=0.2):
        self.base = base.rstrip("/")
        self.token = token
        self.verify = verify
        self._local = threading.local()        # 스레드마다 별도 HTTP 세션
        self.delay = delay

    @property
    def s(self):
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"Authorization": f"Bearer {self.token}", "Accept": "application/json"})
            sess.verify = self.verify
            self._local.session = sess
        return sess

    def call(self, method, payload):
        url = f"{self.base}/api/{method}"
        for attempt in range(8):
            r = self.s.post(url, json=payload, timeout=120)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "5"))
                print(f"    · 속도 제한(429) → {wait}초 대기", flush=True)
                time.sleep(wait + 1)
                continue
            if r.status_code >= 500 and attempt < 3:
                time.sleep(3 * (attempt + 1))
                continue
            if not r.ok:
                if method == "attachments.create" and r.status_code == 400 and "too large" in r.text:
                    try:
                        raise UploadTooLarge(r.json().get("message", r.text))
                    except ValueError:
                        raise UploadTooLarge(r.text[:300])
                raise RuntimeError(f"{method} 실패 {r.status_code}: {r.text[:500]}")
            time.sleep(self.delay)
            return r.json()
        raise RuntimeError(f"{method}: 재시도 한도 초과")

    def ensure_collection(self, name, description=""):
        offset = 0
        while True:
            res = self.call("collections.list", {"limit": 100, "offset": offset})
            for col in res.get("data", []):
                if col.get("name") == name:
                    return col["id"]
            if len(res.get("data", [])) < 100:
                break
            offset += 100
        res = self.call("collections.create", {"name": name[:100], "description": description})
        return res["data"]["id"]

    def upload(self, path, name, ctype, document_id=None):
        data = Path(path).read_bytes()
        payload = {"name": name, "contentType": ctype, "size": len(data)}
        if document_id:
            payload["documentId"] = document_id
        d = self.call("attachments.create", payload)["data"]
        if d.get("mode") == "put" or (d.get("url") and not d.get("uploadUrl")):
            r = requests.put(d["url"], data=data, headers=d.get("headers") or {},
                             verify=self.s.verify, timeout=300)
        else:
            up = d["uploadUrl"]
            same_host = not urlparse(up).netloc or urlparse(up).netloc == urlparse(self.base).netloc
            up = urljoin(self.base + "/", up)
            fields = {k: (v if isinstance(v, str) else json.dumps(v)) for k, v in (d.get("form") or {}).items()}
            files = {"file": (name, data, ctype)}
            if same_host:   # 로컬 저장소: Outline 서버로 업로드(인증 필요)
                r = self.s.post(up, data=fields, files=files, timeout=300)
            else:           # S3 presigned POST: 인증 헤더 없이
                r = requests.post(up, data=fields, files=files, verify=self.s.verify, timeout=300)
        if not r.ok:
            raise RuntimeError(f"파일 업로드 실패 {r.status_code}: {r.text[:300]}")
        time.sleep(self.delay)
        return d["attachment"]["url"]


# ─────────────────────────────────────────────────────────────
# 5. 실행 컨텍스트
# ─────────────────────────────────────────────────────────────
def sniff_type(path, hinted=None, name=""):
    if hinted:
        return hinted
    guess = mimetypes.guess_type(name or path)[0]
    if guess:
        return guess
    head = Path(path).open("rb").read(16)
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:4] == b"GIF8":
        return "image/gif"
    if head[:4] == b"PK\x03\x04":
        return "application/zip"
    if head[:4] == b"%PDF":
        return "application/pdf"
    return "application/octet-stream"


EXT_BY_TYPE = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "application/pdf": ".pdf"}


class Context:
    def __init__(self, opts, space_dir, api, state):
        self.opts = opts
        self.space_dir = space_dir
        self.api = api
        self.state = state                 # {"docs": {file: {id,url}}, "files": {path: url}}
        self.lock = threading.RLock()       # 상태 파일·캐시 동시 접근 보호
        self.skipped = []                  # 크기 제한으로 못 올린 첨부
        self.names = build_name_map(space_dir)   # 첨부 경로 → 원래 파일명

    def resolve_link(self, file):
        doc = self.state["docs"].get(file)
        if doc:
            return doc["url"]
        if self.opts.dry_run:
            return file.replace(".html", ".md")
        return None

    def resolve_file(self, local, name, ctype, page):
        key = str(Path(local).resolve())
        with self.lock:
            if key in self.state["files"]:
                return self.state["files"][key]
        ctype = sniff_type(local, ctype, name)
        if not Path(name).suffix and ctype in EXT_BY_TYPE:
            name += EXT_BY_TYPE[ctype]
        if self.opts.dry_run:
            url = os.path.relpath(local, self.opts.dry_run)
        else:
            size_kb = Path(local).stat().st_size // 1024
            print(f"    ↑ {name} ({size_kb} KB)", flush=True)
            try:
                url = self.api.upload(local, name, ctype, getattr(page, "doc_id", None))
            except UploadTooLarge as e:
                print(f"    ! 건너뜀: {name} ({size_kb} KB) — {e}", flush=True)
                with self.lock:
                    self.skipped.append(f"{page.title} / {name} ({size_kb} KB)")
                return None
        with self.lock:
            self.state["files"][key] = url
            if not self.opts.dry_run:
                save_state(self.opts.state, self.state)
        return url


def load_state(path):
    if path and Path(path).exists():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return {"docs": {}, "files": {}}


def save_state(path, state):
    if path:
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)


# ─────────────────────────────────────────────────────────────
# 6. 메인
# ─────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Confluence HTML 내보내기 → Outline 이관")
    ap.add_argument("export", help="Confluence HTML 내보내기 zip 또는 압축 푼 폴더")
    ap.add_argument("--url", help="Outline 주소 (예: https://outline.domain.com)")
    ap.add_argument("--token", default=os.environ.get("OUTLINE_API_TOKEN"),
                    help="API 키 (ol_api_...) 또는 환경변수 OUTLINE_API_TOKEN")
    ap.add_argument("--collection", help="대상 컬렉션 이름 (없으면 생성, 기본: 스페이스 이름)")
    ap.add_argument("--collection-id", help="기존 컬렉션 ID를 직접 지정")
    ap.add_argument("--home", choices=["flatten", "nest"], default="flatten",
                    help="스페이스 홈 처리: flatten=홈의 하위 페이지를 컬렉션 최상위로(기본), nest=홈 아래에 그대로")
    ap.add_argument("--java-as", default="",
                    help="언어가 java(Confluence 기본값)인 코드 블록을 이 언어로 표시 (기본: 언어 없음)")
    ap.add_argument("--no-meta", dest="meta", action="store_false", help="문서 상단 원본 작성자/일자 줄 생략")
    ap.add_argument("--no-extra-attachments", dest="extra_attachments", action="store_false",
                    help="본문에서 참조하지 않은 첨부파일 목록을 붙이지 않음")
    ap.add_argument("--keep-width", action="store_true", help="Confluence 이미지 표시 폭 유지")
    ap.add_argument("--dry-run", metavar="OUT_DIR", help="업로드 없이 Markdown 파일로만 변환해 저장")
    ap.add_argument("--state", default="c2o_state.json", help="재실행용 진행 상태 파일")
    ap.add_argument("--workdir", default="./c2o_work", help="zip 압축 해제 위치")
    ap.add_argument("--ca-bundle", help="사설 인증서 CA 파일 경로")
    ap.add_argument("--insecure", action="store_true", help="TLS 인증서 검증 끄기 (테스트용)")
    ap.add_argument("--delay", type=float, default=1.0, help="API 호출 간 대기(초)")
    ap.add_argument("--refresh", action="store_true",
                    help="이미 끝난 페이지도 본문을 다시 변환해 덮어씀 (첨부는 다시 올리지 않음)")
    ap.add_argument("--reupload", action="store_true",
                    help="첨부를 원래 파일명으로 다시 업로드 (이전 업로드 기록 무시, --refresh 와 함께 사용)")
    ap.add_argument("--workers", type=int, default=1,
                    help="본문·첨부 단계를 동시에 처리할 페이지 수 (기본 1, 권장 2~4)")
    ap.add_argument("--only", nargs="*", help="지정한 HTML 파일만 2차(본문) 처리 (점검용)")
    opts = ap.parse_args()

    lang_map = {"java": opts.java_as, "none": "", "text": "", "plain": "", "sh": "bash", "shell": "bash",
                "py": "python", "js": "javascript", "yml": "yaml", "ps": "powershell", "c#": "csharp"}
    opts.lang_map = lang_map

    space_dir = extract_export(Path(opts.export), Path(opts.workdir))
    roots = parse_tree(space_dir)
    space_name = re.sub(r"\s*:.*$", "", page_title(space_dir / roots[0].file)) if roots else space_dir.name
    idx = BeautifulSoup((space_dir / "index.html").read_text(encoding="utf-8"), "html.parser")
    for th in idx.find_all("th"):
        if th.get_text(strip=True) == "Name":
            space_name = th.find_next("td").get_text(strip=True) or space_name

    if opts.home == "flatten" and len(roots) >= 1 and roots[0].children:
        home = roots[0]
        roots = [Page(home.file, home.title)] + home.children + roots[1:]

    pages = list(flatten(roots))
    print(f"스페이스: {space_name} · 페이지 {len(pages)}개 · 폴더 {space_dir}")

    # ---------- dry-run ----------
    if opts.dry_run:
        out = Path(opts.dry_run)
        out.mkdir(parents=True, exist_ok=True)
        opts.dry_run = str(out.resolve())
        state = {"docs": {}, "files": {}}
        ctx = Context(opts, space_dir, None, state)
        tree_lines = []

        def show(ps, d=0):
            for p in ps:
                tree_lines.append("  " * d + f"- {p.title}  ({p.file})")
                show(p.children, d + 1)
        show(roots)
        (out / "_tree.txt").write_text("\n".join(tree_lines) + "\n", encoding="utf-8")
        for p in pages:
            md = Converter(space_dir, p, ctx).convert()
            (out / p.file.replace(".html", ".md")).write_text(f"# {p.title}\n\n{md}", encoding="utf-8")
        print(f"변환 완료 → {out}  (트리: _tree.txt)")
        return

    # ---------- 실제 이관 ----------
    if not opts.url or not opts.token:
        sys.exit("--url 과 --token(또는 OUTLINE_API_TOKEN)이 필요합니다.")
    verify = opts.ca_bundle or (not opts.insecure)
    api = Outline(opts.url, opts.token, verify=verify, delay=opts.delay)
    state = load_state(opts.state)
    if opts.reupload:
        state["files"] = {}
    ctx = Context(opts, space_dir, api, state)

    if state.get("collectionId") and not opts.collection_id:
        want = opts.collection or space_name
        try:
            col = api.call("collections.info", {"id": state["collectionId"]})["data"]
        except RuntimeError as e:
            sys.exit(f"상태 파일({opts.state})의 컬렉션을 찾을 수 없습니다(삭제되었을 수 있음): {e}\n"
                     f"→ 새로 이관하려면 --state 에 새 파일 이름을 지정하세요.")
        if col.get("deletedAt") or col.get("archivedAt"):
            sys.exit(f"상태 파일의 컬렉션 '{col.get('name')}'이 삭제/보관 상태입니다. --state 에 새 파일 이름을 지정하세요.")
        if col.get("name") != want:
            sys.exit(f"상태 파일({opts.state})은 컬렉션 '{col.get('name')}'용인데 --collection 은 '{want}' 입니다.\n"
                     f"→ '{want}'로 새로 이관하려면 --state 에 새 파일 이름을 지정하세요.")
    col_id = opts.collection_id or state.get("collectionId") \
        or api.ensure_collection(opts.collection or space_name, f"Confluence 스페이스 '{space_name}'에서 이관")
    state["collectionId"] = col_id
    save_state(opts.state, state)
    print(f"컬렉션: {col_id}")

    # 1차: 문서 골격 생성 (부모 → 자식 순)
    print("[1/2] 문서 생성")

    def create(ps, parent_id=None):
        for p in ps:
            doc = state["docs"].get(p.file)
            if not doc:
                body = {"title": p.title[:100] or "(제목 없음)", "text": "", "publish": True}
                if parent_id:
                    body["parentDocumentId"] = parent_id
                else:
                    body["collectionId"] = col_id
                d = api.call("documents.create", body)["data"]
                doc = {"id": d["id"], "url": d.get("url") or f"/doc/{d['id']}", "title": p.title}
                state["docs"][p.file] = doc
                save_state(opts.state, state)
                print(f"  + {p.title}")
            create(p.children, doc["id"])
    create(roots)

    # 2차: 본문 변환 + 첨부 업로드 + 내용 갱신
    print("[2/2] 본문·첨부 이관")
    done = set(state.get("contentDone", []))
    todo = []
    for i, p in enumerate(pages, 1):
        if opts.only and p.file not in opts.only:
            continue
        if p.file in done and not opts.only and not opts.refresh:
            continue
        todo.append((i, p))

    if not todo:
        print(f"  처리할 페이지가 없습니다 — 상태 파일({opts.state})에 {len(done)}개 페이지가 이미 완료로 기록되어 있습니다.\n"
              f"  이미 이관한 문서를 새 변환 규칙으로 다시 쓰려면 --refresh 를 붙이세요.")
    else:
        print(f"  대상 {len(todo)}개 페이지" + (" (--refresh: 완료된 페이지도 다시 씀)" if opts.refresh else ""))

    def process(i, p):
        p.doc_id = state["docs"][p.file]["id"]
        print(f"  ({i}/{len(pages)}) {p.title}", flush=True)
        md = Converter(space_dir, p, ctx).convert()
        if len(md) > 1_500_000:
            md = md[:1_500_000] + "\n\n*(본문이 너무 길어 잘렸습니다)*\n"
        api.call("documents.update", {"id": p.doc_id, "text": md})
        with ctx.lock:
            done.add(p.file)
            state["contentDone"] = sorted(done)
            save_state(opts.state, state)

    failed = []
    if opts.workers <= 1:
        for i, p in todo:
            process(i, p)
    else:
        print(f"  (동시 처리 {opts.workers}개)")
        with ThreadPoolExecutor(max_workers=opts.workers) as ex:
            futs = {ex.submit(process, i, p): p for i, p in todo}
            for f in as_completed(futs):
                err = f.exception()
                if err:
                    p = futs[f]
                    print(f"  ✗ {p.title} ({p.file}): {err}", flush=True)
                    failed.append(p)
    if failed:
        print(f"\n실패한 페이지 {len(failed)}개 — 원인을 해결한 뒤 같은 명령을 다시 실행하면 이 페이지들만 처리합니다:")
        for p in failed:
            print("  -", p.title, f"({p.file})")
    if ctx.skipped:
        print(f"\n크기 제한으로 올리지 못한 첨부 {len(ctx.skipped)}개 (서버의 FILE_STORAGE_UPLOAD_MAX_SIZE를 늘린 뒤 "
              f"--only <페이지.html> 로 해당 페이지만 다시 처리하세요):")
        for x in ctx.skipped:
            print("  -", x)
    print(f"완료: 컬렉션 {col_id} → {opts.url.rstrip('/')}")


if __name__ == "__main__":
    main()
