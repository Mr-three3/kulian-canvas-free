# -*- coding: utf-8 -*-
"""剧本文件读成纯文本（自动成片第一步「剧本」的上传通道）。

只干一件事：把用户丢进来的文件变成人眼能读、能拆镜的字符串。
拆镜、清场号、切 beat 都是上层的事，这里不碰。

为什么自己解 docx / fdx：项目承诺零依赖（拷走就能跑），
所以用标准库 zipfile + 正则，不装 python-docx、也不装 pypdf。
PDF 故意不做 —— 中文 PDF 的字体是子集化 CID，抽出来十个字九个乱码，
与其给一堆惊悚的乱码，不如直接让用户另存对格式（提示里写清楚）。
"""

import html
import io
import os
import re
import zipfile

MAX_BYTES = 16 * 1024 * 1024        # 单个剧本文件上限 16MB，够一部长片的分场稿
MAX_CHARS = 60000                   # 拆镜用不到更多，超了截断并说明

# 扩展名 → 面板上显示的名字
FMT = {
    ".txt": "纯文本", ".text": "纯文本", ".md": "Markdown", ".markdown": "Markdown",
    ".fountain": "Fountain 剧本", ".spmd": "Fountain 剧本",
    ".fdx": "Final Draft", ".docx": "Word 文档",
    ".rtf": "RTF", ".srt": "字幕", ".vtt": "字幕", ".csv": "分镜表",
}

# 能收的（给前端 accept 用，也用来判断「像不像剧本文件」）
ACCEPT = tuple(FMT.keys())

# 这些是「拖错了地方」，不是格式不支持，提示词要不一样
_MEDIA = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".mp4", ".mov",
          ".webm", ".mp3", ".wav", ".m4a", ".psd", ".ai", ".zip", ".rar", ".7z")


def _fmt_of(name):
    return FMT.get(os.path.splitext(name or "")[1].lower(), "")


def _decode_text(raw):
    """尽量别把人家的中文读成乱码：BOM → UTF-8 → GBK → 繁体 → latin-1。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "replace")
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1", "replace")


def _docx_text(raw):
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise ValueError("这个 .docx 打不开（文件可能坏了，或者其实是 .doc 只改了后缀）")
    names = z.namelist()
    if "word/document.xml" not in names:
        raise ValueError("这个 docx 里没有正文（可能是 .doc 或 WPS 的老格式，用 Word 另存为 .docx）")
    xml = z.read("word/document.xml").decode("utf-8", "replace")
    # 先保结构：制表符 / 换行 / 单元格，再统一去标签
    xml = re.sub(r"<w:tab\b[^>]*/>", "\t", xml)
    xml = re.sub(r"<w:br\b[^>]*/>", "\n", xml)
    xml = re.sub(r"<w:cr\b[^>]*/>", "\n", xml)
    xml = re.sub(r"</w:tc>", "\t", xml)
    xml = re.sub(r"</w:tr>", "\n", xml)
    xml = re.sub(r"</w:p>", "\n", xml)
    # 删除修订/批注里的文字不该出现在正文里，但保留足够简单：整段去标签
    xml = re.sub(r"<[^>]+>", "", xml)
    return html.unescape(xml)


def _fdx_text(raw):
    s = _decode_text(raw)
    # Final Draft 的正文都在 <Text>…</Text> 里，段落类型在 <Paragraph Type="…">
    parts = re.findall(r"<Text[^>]*>(.*?)</Text>", s, re.S)
    if not parts:
        raise ValueError("这个 .fdx 里没找到文字（可能是压缩过的工程文件）")
    out = []
    for p in parts:
        t = html.unescape(re.sub(r"<[^>]+>", "", p)).strip()
        if t:
            out.append(t)
    return "\n".join(out)


def _rtf_text(raw):
    s = _decode_text(raw)
    # 花括号里是分组，先护住转义的花括号，再按分组裁剪
    s = s.replace("\\{", "\x01").replace("\\}", "\x02").replace("\\\\", "\x03")
    s = _rtf_keep_text(s)
    s = s.replace("{", "").replace("}", "")          # 剩下的空分组括号
    s = s.replace("\x01", "{").replace("\x02", "}").replace("\x03", "\\")
    s = s.replace("\\par", "\n").replace("\\line", "\n")
    # \uN 是 Unicode 转义，正数就是码位
    s = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), s)

    def run(m):
        bs = bytes(int(x, 16) for x in re.findall(r"\\'([0-9a-fA-F]{2})", m.group(0)))
        for enc in ("gb18030", "utf-8"):
            try:
                return bs.decode(enc)
            except UnicodeDecodeError:
                pass
        return bs.decode("latin-1", "replace")

    s = re.sub(r"(?:\\'[0-9a-fA-F]{2})+", run, s)
    s = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", s)          # 剩下的控制字
    return s


# RTF 里这些分组是「设置」不是「正文」，整组扔掉，不然字体名会混进剧本里
_RTF_DROP = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "header", "footer",
    "headerl", "headerr", "footerl", "footerr", "listtable", "listoverridetable",
    "rsidtbl", "generator", "themedata", "datastore", "latentstyles", "xmlnstbl",
    "object", "shppict", "nonshppict", "fldinst", "bkmkstart", "bkmkend",
}


def _rtf_keep_text(s):
    """按分组递归：扔掉设置组，保留正文组里的字。"""
    out, i, n = [], 0, len(s)
    while i < n:
        if s[i] != "{":
            out.append(s[i])
            i += 1
            continue
        depth, j = 1, i + 1
        while j < n and depth:
            if s[j] == "{":
                depth += 1
            elif s[j] == "}":
                depth -= 1
            j += 1
        inner = s[i + 1:j - 1] if depth == 0 else s[i + 1:]
        head = re.match(r"\s*\\([a-zA-Z]+)", inner)
        dest = head.group(1) if head else ""
        if dest in _RTF_DROP or inner.lstrip().startswith("\\*"):
            i = j
            continue
        out.append(_rtf_keep_text(inner))
        i = j
    return "".join(out)


def _caption_text(s):
    """字幕文件：去掉序号行和时间轴，只留台词。"""
    s = re.sub(r"^\s*\d+\s*$", "", s, flags=re.M)
    s = re.sub(r"^\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->.*$", "", s, flags=re.M)
    s = re.sub(r"^\s*WEBVTT\s*$", "", s, flags=re.M)
    return s


def tidy(s):
    """统一换行、去不可见字符、把三四行空行压成一行。"""
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("\ufeff", "").replace("\u00a0", " ").replace("\u3000", " ")
    lines = [ln.rstrip() for ln in s.split("\n")]
    out, blank = [], 0
    for ln in lines:
        if ln.strip():
            blank = 0
            out.append(ln)
        else:
            blank += 1
            if blank <= 1:
                out.append("")
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


_SCENE = re.compile(
    r"^\s*(?:[#＃]\s*)?(?:第?\s*[0-9一二三四五六七八九十百]+\s*[场幕集镜]"
    r"|镜头\s*[0-9一二三四五六七八九十]+"
    r"|(?:INT|EXT|I/E)[. ]"
    r"|(?:内景|外景|日景|夜景)[\s·：:]"
    r"|[0-9]{1,3}[.、)）]\s*\S)",
    re.I)


def _count_beats(text):
    """粗数一下「像镜头头」的行数，给前端一个「约 N 镜」的提示，不做承诺。"""
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        return 0
    hits = sum(1 for ln in lines if _SCENE.match(ln))
    return hits or len(lines)


def extract(raw, name="剧本.txt"):
    """文件字节 → {name, fmt, text, chars, lines, beats, note}。读不了就抛 ValueError。"""
    if not raw:
        raise ValueError("文件是空的")
    if len(raw) > MAX_BYTES:
        raise ValueError("文件超过 16MB，先精简一下再传")

    ext = os.path.splitext(name or "")[1].lower()
    fmt = _fmt_of(name)

    if ext in _MEDIA:
        raise ValueError("这里只收剧本文件；图片、视频请直接拖到画布上")

    if ext == ".pdf":
        raise ValueError("PDF 先另存为 .docx 再传 —— 中文 PDF 的文字常被压成图形，抽出来是乱码")
    if ext in (".doc", ".wps", ".pages"):
        raise ValueError("老版 .doc / .wps / .pages 读不了，用 Word 或 WPS 另存成 .docx 再传")

    if ext == ".docx":
        text = _docx_text(raw)
    elif ext == ".fdx":
        text = _fdx_text(raw)
    elif ext == ".rtf":
        text = _rtf_text(raw)
    else:
        text = _decode_text(raw)
        if ext in (".srt", ".vtt"):
            text = _caption_text(text)
        elif ext in (".txt", ".md", ".markdown", ".fountain", ".spmd", ".csv", ".text", ""):
            pass
        else:
            raise ValueError("不支持 %s，换成 txt / md / docx / fdx / rtf 都行" % (ext or "这个格式"))

    text = tidy(text)
    if not text.strip():
        raise ValueError("这个文件里没读到文字（可能是扫描件或纯图片的稿子）")

    note = ""
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rstrip()
        note = "文件太长，只读了前 %d 字（拆镜用不到更多）" % MAX_CHARS
    beats = _count_beats(text)

    return {
        "name": os.path.basename(name or "剧本"),
        "fmt": fmt or "纯文本",
        "text": text,
        "chars": len(text),
        "lines": sum(1 for ln in text.split("\n") if ln.strip()),
        "beats": beats,
        "note": note,
    }
