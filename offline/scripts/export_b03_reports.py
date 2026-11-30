#!/usr/bin/env python3
"""Fill the original B03 Word templates from the two Markdown reports."""

import argparse
from datetime import datetime
from pathlib import Path
import re
import sys

from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Inches, Pt


def render_inline(paragraph, text):
    for part in re.split(r"(\*\*[^*]+\*\*|`[^`]+`)", text):
        if part.startswith("**"):
            paragraph.add_run(part[2:-2]).bold = True
        elif part.startswith("`"):
            paragraph.add_run(part[1:-1])
        else:
            paragraph.add_run(part)


def table_rows(lines):
    return [
        [cell.strip().replace("**", "").replace("`", "") for cell in line.strip().strip("|").split("|")]
        for line in lines
        if not re.fullmatch(r"[ |:\-]+", line.strip())
    ]


def fill_report(pf, markdown, template, destination, team, date, expected_headings):
    doc = pf.new_document(template_path=template, preserve_template_content=True)
    settings = doc.part.part_related_by(RT.SETTINGS)
    external_template = settings.element.find(qn("w:attachedTemplate"))
    if external_template is not None:
        relation_id = external_template.get(qn("r:id"))
        settings.element.remove(external_template)
        if relation_id:
            settings.drop_rel(relation_id)
    first_heading = next(p for p in doc.paragraphs if p.style.name == "Heading 1")
    body = doc._element.body
    start = list(body).index(first_heading._element)
    for element in list(body)[start:]:
        if element.tag != qn("w:sectPr"):
            body.remove(element)

    cover = doc.tables[0]
    if cover.rows[3].height and cover.rows[3].height > Inches(2.2):
        cover.rows[3].height = Inches(2.2)
    signing_date = datetime.strptime(date, "%Y%m%d")
    for paragraph in cover.cell(4, 0).paragraphs:
        if re.search(r"\d{4}年\d{1,2}月\d{1,2}日", paragraph.text):
            identity = f"报名号 {team}" if team else "审阅稿"
            paragraph.clear().add_run(f"{identity}　{signing_date.year}年{signing_date.month}月{signing_date.day}日")
    doc.core_properties.title = template.stem.split("-报名号")[0]

    lines = iter(markdown.read_text(encoding="utf-8").splitlines())
    line = next(lines, None)
    in_code = False
    while line is not None:
        line = line.strip()
        if line.startswith("```"):
            in_code = not in_code
        elif line.startswith("## "):
            text = re.sub(r"^[一二三四五六七八九十]+、", "", line[3:])
            doc.add_heading(text, 1)
        elif line.startswith(("### ", "#### ")):
            level = len(line.split(" ", 1)[0]) - 1
            text = re.sub(r"^\d+(?:\.\d+)+\s+", "", line.split(" ", 1)[1])
            doc.add_heading(text.replace("`", ""), level)
        elif line.startswith("|"):
            rows = [line]
            line = next(lines, None)
            while line is not None and line.strip().startswith("|"):
                rows.append(line)
                line = next(lines, None)
            table = pf.three_line_table(doc, table_rows(rows))
            table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
            for row in table.rows:
                row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
                for cell in row.cells:
                    for p in cell.paragraphs:
                        p.paragraph_format.space_after = Pt(3)
                        for run in p.runs:
                            run.font.size = Pt(9.5)
            continue
        elif line.startswith("$$") and line.endswith("$$"):
            pf.equation(doc, line[2:-2].strip())
        elif match := re.fullmatch(r"!\[(.+)\]\((.+)\)", line):
            caption, file_name = match.groups()
            figure = (markdown.parent / file_name).resolve()
            if not figure.is_file():
                raise FileNotFoundError(figure)
            pic = doc.add_paragraph()
            pic.paragraph_format.keep_with_next = True
            pic.alignment = WD_ALIGN_PARAGRAPH.CENTER
            pic.add_run().add_picture(str(figure), width=Inches(5.45))
            doc.add_paragraph(caption, style="图题注")
        elif re.match(r"^表 \d+ ", line):
            caption = doc.add_paragraph(line, style="表题注")
            caption.paragraph_format.keep_with_next = True
        elif line and line != "---" and not line.startswith("# "):
            style = "Body Text First Indent"
            if line.startswith("- "):
                line = "• " + line[2:]
            if line.startswith("> "):
                line = line[2:]
            paragraph = doc.add_paragraph(style=style)
            render_inline(paragraph, line)
            if in_code:
                for run in paragraph.runs:
                    run.font.name = "Courier New"
        line = next(lines, None)

    headings = [p.text for p in doc.paragraphs if p.style.name == "Heading 1"]
    if headings != expected_headings:
        raise ValueError(f"Official headings differ: {headings!r}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    doc.save(destination)
    print(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--team")
    args = parser.parse_args()
    entry = args.skill_root / "tools" / "docx" / "scripts"
    sys.path.insert(0, str(entry))
    import paper_format as pf

    offline = Path(__file__).resolve().parents[1]
    private_id = args.team or "审阅稿"
    for source, label, headings in (
        ("design_plan.md", "设计方案", ["动态场景建模", "多智能体体系设计", "实验验证"]),
        ("experiment_report.md", "实验结果分析报告", ["实验概述", "实验数据", "实验数据分析"]),
    ):
        stem = f"资源受限环境下通信网络资源管控智能体{label}"
        fill_report(
            pf, offline / "docs" / source, offline.parent / "赛题" / f"{stem}-报名号-YYYYMMDD模板.docx",
            args.output / f"{stem}-{private_id}-{args.date}.docx", args.team, args.date, headings,
        )


if __name__ == "__main__":
    main()
