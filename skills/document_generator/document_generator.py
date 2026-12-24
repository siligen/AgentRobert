#!/usr/bin/env python3
"""
Pure Python Document Generator & Exporter
Processes a Markdown file, executes embedded Python figure-generation code,
and builds a Word (.docx) document using python-docx and markdown-it-py.

Dependencies:
    pip install python-docx markdown-it-py matplotlib
"""

import os
import re
import sys
import argparse
from typing import List, Dict, Any

from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

# ---------------------------------------------------------------------------
# Figure Execution Engine
# ---------------------------------------------------------------------------

def execute_figure_blocks(md_content: str, work_dir: str) -> str:
    """
    Finds ```python figure="filename.ext" code blocks, executes them,
    and replaces the code block with standard Markdown image syntax.
    """
    pattern = re.compile(r'```python\s+figure=["\']([^"\']+)["\']\s*\n(.*?)\n```', re.DOTALL)

    def replacer(match):
        filename = match.group(1)
        code = match.group(2)
        filepath = os.path.join(work_dir, filename)

        print(f"[*] Executing Python figure code to generate: {filename}")
        
        # Execute python script in isolation
        exec_globals = {"__name__": "__main__"}
        
        # Change working directory temporarily so plt.savefig saves relative to work_dir
        orig_cwd = os.getcwd()
        try:
            os.chdir(work_dir)
            exec(code, exec_globals)
        except Exception as e:
            print(f"[!] Error executing figure code for {filename}: {e}", file=sys.stderr)
        finally:
            os.chdir(orig_cwd)

        return f"![{filename}]({filename})\n"

    return pattern.sub(replacer, md_content)


# ---------------------------------------------------------------------------
# Markdown AST to DOCX Converter
# ---------------------------------------------------------------------------

class DocxBuilder:
    """Converts a Markdown-it AST tree into python-docx elements."""

    def __init__(self, doc: Document, work_dir: str):
        self.doc = doc
        self.work_dir = work_dir

    def build(self, node: SyntaxTreeNode):
        """Walks the Markdown AST root node."""
        for child in node.children:
            self.render_node(child)

    def render_node(self, node: SyntaxTreeNode, container=None):
        """Renders individual AST nodes into the document or container."""
        tag = node.type

        if tag == "heading":
            level = int(node.tag[1]) if len(node.tag) > 1 else 1
            p = self.doc.add_heading(level=min(level, 6))
            self.render_inlines(node, p)

        elif tag == "paragraph":
            # Check if paragraph only contains an image
            if len(node.children) == 1 and node.children[0].type == "inline":
                inline_node = node.children[0]
                if len(inline_node.children) == 1 and inline_node.children[0].type == "image":
                    self.render_image(inline_node.children[0])
                    return

            p = container.add_paragraph() if container else self.doc.add_paragraph()
            self.render_inlines(node, p)

        elif tag == "bullet_list":
            for item in node.children:
                p = self.doc.add_paragraph(style='List Bullet')
                self.render_inlines(item, p)

        elif tag == "ordered_list":
            for item in node.children:
                p = self.doc.add_paragraph(style='List Number')
                self.render_inlines(item, p)

        elif tag == "blockquote":
            for child in node.children:
                p = self.doc.add_paragraph(style='Quote') if hasattr(self.doc.styles, 'Quote') else self.doc.add_paragraph()
                self.render_inlines(child, p)

        elif tag == "code_block" or tag == "fence":
            p = self.doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.3)
            run = p.add_run(node.content)
            run.font.name = 'Courier New'
            run.font.size = Pt(9.5)
            run.font.color.rgb = RGBColor(0x33, 0x33, 0x33)

        elif tag == "table":
            self.render_table(node)

        elif tag == "hr":
            p = self.doc.add_paragraph()
            p_format = p.paragraph_format
            p_format.space_before = Pt(12)
            p_format.space_after = Pt(12)

    def render_inlines(self, parent_node: SyntaxTreeNode, paragraph):
        """Applies inline formatting (bold, italic, code, links) to a paragraph."""
        for node in parent_node.children:
            if node.type == "inline":
                self.render_inlines(node, paragraph)
            elif node.type == "text":
                paragraph.add_run(node.content)
            elif node.type == "em":
                p_temp = self.doc.add_paragraph()
                self.render_inlines(node, p_temp)
                for run in p_temp.runs:
                    run.italic = True
                    paragraph._p.append(run._r)
            elif node.type == "strong":
                p_temp = self.doc.add_paragraph()
                self.render_inlines(node, p_temp)
                for run in p_temp.runs:
                    run.bold = True
                    paragraph._p.append(run._r)
            elif node.type == "code_inline":
                run = paragraph.add_run(node.content)
                run.font.name = 'Courier New'
                run.font.size = Pt(9.5)
            elif node.type == "image":
                self.render_image(node)
            elif node.type == "softbreak" or node.type == "hardbreak":
                paragraph.add_run("\n")

    def render_image(self, image_node: SyntaxTreeNode):
        """Inserts an image into the document."""
        src = image_node.attrs.get("src", "")
        img_path = os.path.join(self.work_dir, src)

        if os.path.exists(img_path):
            print(f"[*] Embedding image: {src}")
            p = self.doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            run = p.add_run()
            run.add_picture(img_path, width=Inches(5.5))
        else:
            print(f"[!] Warning: Image file not found at {img_path}", file=sys.stderr)

    def render_table(self, table_node: SyntaxTreeNode):
        """Renders a Markdown table into a Word table."""
        rows_data = []
        for child in table_node.children:
            if child.type in ("thead", "tbody"):
                for row in child.children:
                    if row.type == "tr":
                        row_cells = []
                        for cell in row.children:
                            row_cells.append(cell.content.strip())
                        rows_data.append(row_cells)

        if not rows_data:
            return

        num_rows = len(rows_data)
        num_cols = max(len(r) for r in rows_data)

        table = self.doc.add_table(rows=num_rows, cols=num_cols)
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.style = 'Table Grid'

        for r_idx, row in enumerate(rows_data):
            for c_idx, cell_value in enumerate(row):
                if c_idx < num_cols:
                    cell = table.cell(r_idx, c_idx)
                    cell.text = cell_value
                    if r_idx == 0:
                        # Make header row bold
                        for p in cell.paragraphs:
                            for run in p.runs:
                                run.bold = True

        self.doc.add_paragraph()  # spacing after table


# ---------------------------------------------------------------------------
# Main Routine
# ---------------------------------------------------------------------------

def convert_markdown_to_docx(input_md_path: str, output_docx_path: str):
    """Main workflow to convert Markdown with figure code to DOCX."""
    input_md_path = os.path.abspath(input_md_path)
    output_docx_path = os.path.abspath(output_docx_path)
    work_dir = os.path.dirname(input_md_path)

    if not os.path.exists(input_md_path):
        print(f"[!] Input file not found: {input_md_path}", file=sys.stderr)
        sys.exit(1)

    # 1. Read Markdown content
    with open(input_md_path, 'r', encoding='utf-8') as f:
        raw_md = f.read()

    # 2. Execute Python figure blocks and update image tags
    processed_md = execute_figure_blocks(raw_md, work_dir)

    # 3. Parse Markdown into AST using markdown-it-py
    md_parser = MarkdownIt("commonmark", {"html": False}).enable("table")
    tokens = md_parser.parse(processed_md)
    ast_root = SyntaxTreeNode(tokens)

    # 4. Initialize python-docx Document
    doc = Document()

    # Set default standard margins (1 inch)
    sections = doc.sections
    for section in sections:
        section.top_margin = Inches(1)
        section.bottom_margin = Inches(1)
        section.left_margin = Inches(1)
        section.right_margin = Inches(1)

    # 5. Build Word document from AST
    builder = DocxBuilder(doc, work_dir)
    builder.build(ast_root)

    # 6. Save final Word file
    doc.save(output_docx_path)
    print(f"[+] Successfully created document: {output_docx_path}")


def main():
    parser = argparse.ArgumentParser(description="Pure-Python Markdown to DOCX Converter with Figure Generation.")
    parser.add_argument("input_md", help="Path to input Markdown file.")
    parser.add_argument("output_docx", help="Path to output Word (.docx) file.")
    args = parser.parse_args()

    convert_markdown_to_docx(args.input_md, args.output_docx)


if __name__ == "__main__":
    main()