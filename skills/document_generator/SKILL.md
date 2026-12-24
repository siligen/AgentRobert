Skill: Document Generation & Export
Description
This skill enables the agent to generate rich Microsoft Word (.docx) documents from an intermediate Markdown (.md) file using a pure Python workflow. It dynamically executes embedded Python figure-generation code (e.g., Matplotlib plots or custom vector drawings) and embeds the generated images directly into the compiled Word document.
Workflow
	1	Generate Content: Draft the intermediate Markdown (.md) document.
	2	Embed Figures: Include executable Python code blocks that produce image files (.svg or .png).
	3	Execute Conversion: Run document_generator.py to execute the figure code, parse the Markdown, and build the .docx document.
Python Dependencies
Install all required libraries via pip (no system binaries required):
pip install python-docx markdown-it-py matplotlib

Syntax for Embedding Figures
To embed a dynamically generated figure, use a Python code block and append figure="filename.svg" (or .png) to the language header.
Python Plot / Diagram Example
Write Python code (e.g., using matplotlib or drawsvg) that saves an image to the specified filename:
```python figure="sales_chart.svg"
import matplotlib.pyplot as plt

x = ['Q1', 'Q2', 'Q3', 'Q4']
y = [12, 28, 19, 35]

plt.figure(figsize=(6, 3.5))
plt.bar(x, y, color='#3B82F6')
plt.title('Quarterly Revenue ($K)')
plt.tight_layout()
plt.savefig('sales_chart.svg')
```

Execution
Run the conversion command:
python document_generator.py draft.md output.docx

The generator will:
	1	Scan for figure="..." code blocks.
	2	Execute the embedded Python code to output vector or raster graphic files.
	3	Replace the code blocks with standard Markdown image markup.
	4	Parse the Markdown AST and construct a styled .docx file using python-docx.
