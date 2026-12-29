#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
修复中文小说 TXT 中“一句话中间被插入换行”的错误分段。

判断依据（只看分段处两侧的字符，不改动其他任何内容）：
  1. 上一段的末尾是汉字、字母、数字，或者是“，、·”这类不能结束段落的标点，
     或者是“《（【”这类左括号/左引号 —— 说明句子没说完；
  2. 下一段的开头是“，。、；：？！”或“”》）】”这类不可能出现在段首的标点。
满足其一，就把下一段接回上一段（并去掉下一段开头的缩进空格）。
单独成行的“。”“。””“！””等句子尾巴、单独成行的““”“《”等句子开头，
以及被从中间拆成两行的“——”“……”，也会接回去。

为了避免误伤，下列情况不合并：
  * 空行、章节标题（第X章 等）、纯符号分隔行（如 “-”、“※※※”、“***”、单独的“……”“——”）；
  * 上一段以汉字结尾、下一段以对话 “……” 开头（多半是作者漏了句号，而不是断句）；
    但如果下一段开头只是一个被引号括起来的短词（如 “面试”。），仍然合并；
  * 两行都是“标签：内容”的格式（如 项目编号：XXX / 项目等级：XXX）；
  * 连续几行都是以同一个“，”或“、”结尾的短行（作者有意一行一项的列表）；
  * 默认跳过第一章之前的文案/简介，以及“作者有话要说”之后的作者留言（可用 --all 关闭）。

文件编码（UTF-8 / GB18030 等）和换行符（CRLF / LF）会被自动识别并原样保留。

用法：
  python3 fix_broken_paragraphs.py 小说.txt                  # 输出到 小说_fixed.txt
  python3 fix_broken_paragraphs.py 小说.txt -o 输出.txt
  python3 fix_broken_paragraphs.py 小说.txt --report 修改记录.txt   # 同时输出每一处修改
  python3 fix_broken_paragraphs.py 小说.txt --dry-run --report -   # 只看会改哪些地方
"""

import argparse
import os
import re
import sys

# ---------------------------------------------------------------- 字符分类

# 段首的缩进 / 段尾的空白
INDENT_CHARS = ' \t\u3000\u00a0\ufeff'

# 左引号、左括号：出现在段尾说明话还没说完
OPENERS = set('“‘「『（(《〈【〔[{<')
# 段尾出现这些标点，说明句子还没结束
SOFT_END = set('，、,·•')
# 不可能出现在段首的标点
CLOSERS_START = set('”’」』）)》〉】〕]}>')       # 右引号、右括号
TERMINALS_START = set('。！？!?')                 # 句末标点
SOFT_START = set('，、；：,;:')                   # 句中标点
# 真正的句末标点
SENTENCE_END = set('。！？!?')

OPEN_QUOTES = set('“‘「『')

CHAPTER_RE = re.compile(
    r'^[\s\u3000]*('
    r'第[\s\u3000]*[0-9０-９零〇一二两三四五六七八九十百千万]+[\s\u3000]*[章节回卷集部篇幕]'
    r'|(楔子|序章|序言|序|引子|引言|前言|尾声|后记|终章|番外|完结感言)([\s\u3000:：·.\-—]|$)'
    r'|(chapter|Chapter|CHAPTER)\s*\d+'
    r')'
)
# 作者留言区的开始
NOTE_START_RE = re.compile(r'^[\s\u3000]*(作者有话要说|作者有话说|作者的话)|^[\s\u3000]*※{10,}[\s\u3000]*$')
# “标签：内容”格式，例如 项目编号：X-001
KV_RE = re.compile(r'^[\s\u3000]*[“‘【\[]?[^\s\u3000：:，,。！？“”]{1,10}[】\]]?[：:]')
# 段首是一个被引号括起来的短词，后面还有内容，例如 “面试”。 / “环保主义”，而是……
SHORT_QUOTED_TERM_RE = re.compile(r'^[“‘「『][^“”‘’「」『』。！？!?…\n]{1,12}[”’」』].')
# 【附言】这种独占一行的标签
BRACKET_LABEL_RE = re.compile(r'^[\s\u3000]*【[^】]*】[：:]?[\s\u3000]*$')


def is_word_char(ch):
    """汉字、字母、数字（含全角）。"""
    if ch.isalnum():
        return True
    o = ord(ch)
    return (0x3400 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x2FFFF
            or ch in '〇')


def is_blank(line):
    return line.strip(INDENT_CHARS + '\r\n') == ''


def is_separator(line):
    """不含任何文字的行，例如 - 、＊、※※※、━━━ 等分隔线。
    注意：只有“。”“。”” “！”“”” 这类句中/句末标点的行不是分隔线，
    而是被断开的句子尾巴，需要接回上一行。"""
    s = line.strip(INDENT_CHARS)
    if not s or any(is_word_char(c) for c in s):
        return False
    # 以句中/句末标点开头的行（如 “。”），是上一句的尾巴；
    # 以左引号/左括号结尾的行（如 ““”、“《”），是下一句的开头。
    return s[0] not in CLOSERS_START | TERMINALS_START | SOFT_START and s[-1] not in OPENERS


def is_heading(line):
    return bool(CHAPTER_RE.match(line))


LIST_MAX_LEN = 25


def find_list_items(lines):
    """找出作者有意排成一行一项的列表行：
    相邻的短行以同一个“，”或“、”结尾，例如
        安妮特·贝宁《美国丽人》，
        朱丽安·摩尔《爱到尽头》，
    这种行不和下一行合并。"""
    def key(line):
        s = line.strip(INDENT_CHARS)
        if s and len(s) <= LIST_MAX_LEN and s[-1] in '，、':
            return s[-1]
        return None
    keys = [key(l) for l in lines]
    flags = [False] * len(lines)
    for i in range(len(lines) - 1):
        if keys[i] and keys[i] == keys[i + 1]:
            flags[i] = flags[i + 1] = True
    return flags


# ---------------------------------------------------------------- 判断逻辑

def should_merge(a, b):
    """a: 上一段（可能已经合并过）；b: 下一行原文。返回 (是否合并, 原因)。"""
    a_s = a.rstrip(INDENT_CHARS)
    b_s = b.lstrip(INDENT_CHARS)
    if not a_s or not b_s:
        return False, ''
    # 两个字符的标点“——”“……”被从中间拆开了
    for mark in '—…':
        if a_s[-1] == mark and a_s[-2:] != mark * 2 and b_s[0] == mark and b_s[:2] != mark * 2:
            return True, f'“{mark * 2}”被拆开'
    if is_heading(a) or is_heading(b) or is_separator(a) or is_separator(b):
        return False, ''
    if BRACKET_LABEL_RE.match(b):
        return False, ''
    if KV_RE.match(a) and KV_RE.match(b):
        return False, ''

    last, first = a_s[-1], b_s[0]

    # ① 下一段以不能出现在段首的标点开头
    if first in CLOSERS_START:
        return True, f'段首是“{first}”'
    if first in TERMINALS_START:
        if last in SENTENCE_END:
            return False, ''
        return True, f'段首是“{first}”'
    if first in SOFT_START:
        if last in SENTENCE_END:      # 例如 “……发布会。” 换行 “、MSNBC……” 多半是原文缺字，不动
            return False, ''
        return True, f'段首是“{first}”'

    # ② 上一段的结尾说明句子没完
    if last in OPENERS:
        return True, f'段尾是“{last}”'
    if last in SOFT_END:
        return True, f'段尾是“{last}”'
    if is_word_char(last):
        if first in OPEN_QUOTES and not SHORT_QUOTED_TERM_RE.match(b_s):
            # 上一段没标点、下一段是一句对白：更可能是作者漏了句号，保留分段
            return False, ''
        return True, '段尾无标点'
    return False, ''


def join(a, b):
    """把 b 接到 a 后面：去掉 a 尾部空白和 b 开头的缩进。
    如果原来两边都是英文字母/数字且中间有空格，就保留一个空格。"""
    a_s = a.rstrip(INDENT_CHARS)
    b_s = b.lstrip(INDENT_CHARS)
    had_space = any(c in ' \t\u00a0' for c in a[len(a_s):])
    if had_space and a_s and b_s and a_s[-1].isascii() and a_s[-1].isalnum() \
            and b_s[0].isascii() and b_s[0].isalnum():
        return a_s + ' ' + b_s
    return a_s + b_s


# ---------------------------------------------------------------- 文件读写

def detect_encoding(data, forced=None):
    if forced:
        return forced
    if data.startswith(b'\xef\xbb\xbf'):
        return 'utf-8-sig'
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return 'utf-16'
    try:
        data.decode('utf-8')
        return 'utf-8'
    except UnicodeDecodeError:
        pass
    for enc in ('gb18030', 'big5'):
        try:
            data.decode(enc)
            return enc
        except UnicodeDecodeError:
            pass
    return 'gb18030'


def split_lines(text):
    """拆成 [(行内容, 换行符), ...]，换行符原样保留。"""
    parts = re.split(r'(\r\n|\n|\r)', text)
    pairs = []
    for i in range(0, len(parts), 2):
        line = parts[i]
        nl = parts[i + 1] if i + 1 < len(parts) else ''
        pairs.append((line, nl))
    if pairs and pairs[-1] == ('', ''):
        pairs.pop()
    return pairs


def tag_regions(lines, process_all):
    """给每一行标记 True（正文，可处理）/ False（跳过）。"""
    if process_all:
        return [True] * len(lines)
    has_heading = any(is_heading(l) for l in lines)
    in_body = not has_heading          # 没有章节标题的文件：全部当正文
    tags = []
    for l in lines:
        if is_heading(l):
            in_body = True
            tags.append(True)
            continue
        if NOTE_START_RE.match(l):
            in_body = False
        tags.append(in_body)
    return tags


def fix_text(text, process_all=False):
    pairs = split_lines(text)
    lines = [p[0] for p in pairs]
    tags = tag_regions(lines, process_all)
    list_items = find_list_items(lines)

    out = []        # [文本, 换行符, 是否正文, 起始行号, 最后一行的下标]
    changes = []    # (上一段起始行号, 被接上的行号, 上一段末尾, 下一行开头, 原因)
    for idx, (line, nl) in enumerate(pairs):
        if out and tags[idx] and out[-1][2] and not list_items[out[-1][4]]:
            ok, reason = should_merge(out[-1][0], line)
            if ok:
                prev = out[-1][0]
                changes.append((out[-1][3], idx + 1,
                                prev.rstrip(INDENT_CHARS)[-20:],
                                line.lstrip(INDENT_CHARS)[:20], reason))
                out[-1][0] = join(prev, line)
                out[-1][1] = nl
                out[-1][4] = idx
                continue
        out.append([line, nl, tags[idx], idx + 1, idx])
    return ''.join(o[0] + o[1] for o in out), changes


def main(argv=None):
    ap = argparse.ArgumentParser(description='删除中文小说里一句话中间被错误插入的分段（换行）。')
    ap.add_argument('input', help='输入的 txt 文件')
    ap.add_argument('-o', '--output', help='输出文件（默认：原文件名_fixed.txt）')
    ap.add_argument('--encoding', help='输入编码（默认自动识别：UTF-8 / GB18030 / Big5）')
    ap.add_argument('--out-encoding', help='输出编码（默认与输入相同）')
    ap.add_argument('--report', help='把每一处修改写到这个文件，用 - 表示打印到屏幕')
    ap.add_argument('--dry-run', action='store_true', help='只统计/报告，不写输出文件')
    ap.add_argument('--all', action='store_true',
                    help='也处理第一章之前的文案和“作者有话要说”部分（默认跳过）')
    args = ap.parse_args(argv)

    with open(args.input, 'rb') as f:
        data = f.read()
    enc = detect_encoding(data, args.encoding)
    text = data.decode(enc)

    fixed, changes = fix_text(text, process_all=args.all)

    if args.report:
        rows = [f'第{a}行 + 第{b}行  [{why}]  …{x} ⏎ {y}…' for a, b, x, y, why in changes]
        report = '\n'.join(rows) + ('\n' if rows else '')
        if args.report == '-':
            sys.stdout.write(report)
        else:
            with open(args.report, 'w', encoding='utf-8') as f:
                f.write(report)

    out_enc = args.out_encoding or enc
    if not args.dry_run:
        out_path = args.output
        if not out_path:
            root, ext = os.path.splitext(args.input)
            out_path = root + '_fixed' + (ext or '.txt')
        with open(out_path, 'wb') as f:
            f.write(fixed.encode(out_enc))
        print(f'编码：{enc}　修复了 {len(changes)} 处错误分段　已保存到：{out_path}', file=sys.stderr)
    else:
        print(f'编码：{enc}　发现 {len(changes)} 处错误分段（dry-run，未写文件）', file=sys.stderr)


if __name__ == '__main__':
    main()
