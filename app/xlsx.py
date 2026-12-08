"""纯标准库生成 .xlsx —— 不依赖 openpyxl，兼容 Win2012 / Python3.10 离线环境。

要点：
  1. 编码列（text_cols 指定的列下标，0 起）用 inlineStr + numFmtId=164(@) 文本样式，
     Excel/WPS 打开不会把 001234 转成 1234，也不会变科学计数法。
  2. 冻结首行表头、列宽按内容自适应、表头加粗带底色。
  3. 其余列：number 走数值单元格（可参与求和/透视），字符串走文本单元格。
  4. row_styles 可选：每行一个 {"fill":"FFFDE9E9","font":"FFB71C1C","bold":bool}，
     把页面行底色（超期红/缺工时红/预警黄/超配橙/预示淡黄）带进 Excel。

调用：build_xlsx(headers, rows, text_cols=[], row_styles=None) -> bytes
"""
import io
import zipfile


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _col_name(n):
    """1 -> A, 26 -> Z, 27 -> AA"""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _width(v):
    s = "" if v is None else str(v)
    w = sum(2 if ord(c) > 127 else 1 for c in s)
    return min(max(w + 2, 8), 48)


def _argb(c):
    """颜色转 8 位 ARGB：支持 'FFB71C1C' / '#FFB71C1C' / 'B71C1C'。"""
    if not c:
        return None
    s = str(c).lstrip("#").upper()
    if len(s) == 6:
        s = "FF" + s
    return s


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
    '</Types>'
)

_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
    '</Relationships>'
)

_WORKBOOK = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<sheets><sheet name="导出结果" sheetId="1" r:id="rId1"/></sheets></workbook>'
)

_WORKBOOK_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    '</Relationships>'
)


def _build_styles(row_styles):
    """根据每行的 fill/font/bold 生成 styles.xml，返回 (styles_xml, style_map)。

    style_map[(fill,font,bold)] = (数值列 xf 下标, 文本列 xf 下标)。
    基础：0=常规(数值) 1=文本(@) 2=表头(粗体+底色)。
    """
    fonts = [(None, False)]      # 0 常规
    fonts.append((None, True))   # 1 表头粗体
    font_idx = {fonts[0]: 0, fonts[1]: 1}
    fills = [None, None, "FFDCE6F1"]  # 0 none 1 gray125 2 表头底色
    fill_idx = {}
    for f in fills[2:]:
        fill_idx[f] = fills.index(f)

    # 先登记所有行样式用到的字体/填充
    keys = []
    for st in row_styles:
        st = st or {}
        fill = _argb(st.get("fill"))
        font = _argb(st.get("font"))
        bold = bool(st.get("bold"))
        key = (fill, font, bold)
        if key in keys:
            continue
        keys.append(key)
        fk = (font, bold)
        if fk not in font_idx:
            font_idx[fk] = len(fonts)
            fonts.append(fk)
        if fill and fill not in fill_idx:
            fill_idx[fill] = len(fills)
            fills.append(fill)

    # cellXfs：基础 3 个 + 每个行样式 2 个（数值 / 文本）
    xfs = [
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>',                                  # 0
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>',          # 1 文本
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>',      # 2 表头
    ]
    style_map = {}
    for key in keys:
        fill, font, bold = key
        fid = font_idx[(font, bold)]
        flid = fill_idx.get(fill, 0)
        apply = ('applyFont="1" ' if bold or font else '') + ('applyFill="1" ' if fill else '')
        num_i = len(xfs)
        xfs.append('<xf numFmtId="0" fontId="%d" fillId="%d" borderId="0" xfId="0" %s/>' % (fid, flid, apply))
        txt_i = len(xfs)
        xfs.append('<xf numFmtId="164" fontId="%d" fillId="%d" borderId="0" xfId="0" %s applyNumberFormat="1"/>'
                   % (fid, flid, apply))
        style_map[key] = (num_i, txt_i)

    fxml = []
    for color, bold in fonts:
        if bold:
            fxml.append('<font><b/>' + ('<color rgb="%s"/>' % color if color else '')
                        + '<sz val="11"/><name val="Calibri"/></font>')
        else:
            fxml.append('<font>' + ('<color rgb="%s"/>' % color if color else '')
                        + '<sz val="11"/><name val="Calibri"/></font>')
    flxml = ['<fill><patternFill patternType="none"/></fill>',
             '<fill><patternFill patternType="gray125"/></fill>']
    for color in fills[2:]:
        flxml.append('<fill><patternFill patternType="solid"><fgColor rgb="%s"/><bgColor indexed="64"/></patternFill></fill>' % color)

    styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="@"/></numFmts>'
        '<fonts count="%d">%s</fonts>' % (len(fonts), ''.join(fxml))
        + '<fills count="%d">%s</fills>' % (len(flxml), ''.join(flxml))
        + '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="%d">%s</cellXfs>' % (len(xfs), ''.join(xfs))
        + '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>'
    )
    return styles, style_map


def build_xlsx(headers, rows, text_cols=None, row_styles=None):
    """headers: 中文表头列表；rows: 二维数组；text_cols: 需强制文本的列下标集合(0起)；
    row_styles: 每行样式 dict 列表（fill/font/bold）。返回 xlsx bytes。"""
    text_cols = set(int(x) for x in (text_cols or []))
    headers = [str(h) for h in headers]
    ncol = len(headers)
    rows = [list(r) for r in (rows or [])]
    row_styles = list(row_styles or [])
    styles_xml, style_map = _build_styles(row_styles)

    s = io.StringIO()
    s.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')
    s.write('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    s.write('<sheetViews><sheetView workbookViewId="0">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            '</sheetView></sheetViews>')
    s.write('<cols>')
    for ci in range(ncol):
        sample = [headers[ci]] + [r[ci] if ci < len(r) else "" for r in rows[:200]]
        s.write('<col min="%d" max="%d" width="%d" customWidth="1"/>' % (ci + 1, ci + 1, max(_width(x) for x in sample)))
    s.write('</cols><sheetData>')

    s.write('<row r="1" ht="20" customHeight="1">')
    for ci, h in enumerate(headers):
        s.write('<c r="%s1" s="2" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                % (_col_name(ci + 1), _esc(h)))
    s.write('</row>')

    for ri, row in enumerate(rows):
        st = row_styles[ri] if ri < len(row_styles) else None
        st = st or {}
        key = (_argb(st.get("fill")), _argb(st.get("font")), bool(st.get("bold")))
        num_s, txt_s = style_map.get(key, (0, 1))
        has_style = key in style_map
        s.write('<row r="%d">' % (ri + 2))
        for ci in range(ncol):
            v = row[ci] if ci < len(row) else None
            ref = "%s%d" % (_col_name(ci + 1), ri + 2)
            if v is None or v == "":
                # 有行底色时连空格也写样式，保证整行颜色不断裂
                if has_style:
                    s.write('<c r="%s" s="%d" t="inlineStr"><is><t></t></is></c>' % (ref, txt_s))
                continue
            if ci in text_cols or isinstance(v, str):
                s.write('<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                        % (ref, txt_s, _esc(v)))
            elif isinstance(v, bool):
                s.write('<c r="%s" s="%d"><v>%d</v></c>' % (ref, num_s, 1 if v else 0))
            else:
                s.write('<c r="%s" s="%d"><v>%s</v></c>' % (ref, num_s, _esc(v)))
        s.write('</row>')
    s.write('</sheetData></worksheet>')
    sheet = s.getvalue()

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _ROOT_RELS)
        z.writestr("xl/workbook.xml", _WORKBOOK)
        z.writestr("xl/_rels/workbook.xml.rels", _WORKBOOK_RELS)
        z.writestr("xl/styles.xml", styles_xml)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return out.getvalue()
