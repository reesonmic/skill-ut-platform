"""Format the Jira Wiki elements used in issue descriptions as Markdown."""

import re


HEADING = re.compile(r"h([1-6])\.\s+(.+)")
BULLET = re.compile(r"[ \t]*(\*+)\s+(.+)")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
CODE_BLOCK = re.compile(r"\{(noformat|code)(?::([^}]+))?\}")
INLINE = re.compile(
    r"(?P<ticks>`+).*?(?P=ticks)(?!`)"  # Preserve existing Markdown code spans.
    r"|(?<!\\)\{\{\{\}(?P<wrapped>.*?)\{\}\}\}"
    r"|(?<!\\)\{\{(?P<mono>.*?)\}\}(?!\})"
    r"|(?<!\\)\[(?P<label>[^\[\]|]+)\|(?P<url>https?://[^\]\s]+)\]"
)
# Jira Wiki character macros. Only the ones with an unambiguous Markdown counterpart
# are converted; '#' lists and '|*head*|' tables stay as written because they are
# equally valid Markdown and rewriting them would corrupt already-Markdown bodies.
MACRO = re.compile(r"\{color(?::[^}\r\n]*)?\}|\{\*\}|\{-\}|\{\+\}")
MACRO_TEXT = {"{*}": "**", "{-}": "~~", "{+}": ""}


def macros(text):
    def render(match):
        token = match[0]
        return "" if token.startswith("{color") else MACRO_TEXT[token]

    return MACRO.sub(render, text)


def backticks(value, minimum):
    return "`" * max([minimum] + [len(run) + 1 for run in re.findall(r"`+", value)])


def inline(text, table=False):
    def render(match):
        if match["ticks"]:
            return match[0]
        if match["url"]:
            dest = match["url"]
            if "(" in dest or ")" in dest:
                dest = f"<{dest}>"
            result = f"[{match['label']}]({dest})"
        else:
            value = match["mono"] if match["mono"] is not None else match["wrapped"]
            if not value:
                return ""
            fence = backticks(value, 1)
            pad = " " if value.startswith("`") or value.endswith("`") else ""
            result = f"{fence}{pad}{value}{pad}{fence}"
        return re.sub(r"(?<!\\)\|", r"\\|", result) if table else result

    return INLINE.sub(render, text)


def table_cells(line, delimiter):
    line = line.strip()
    if not line.startswith(delimiter) or not line.endswith(delimiter) or len(line) < 2 * len(delimiter):
        return []
    content = inline(line[len(delimiter):-len(delimiter)], table=True)
    return [cell.strip() for cell in re.split(r"(?<!\\)" + re.escape(delimiter), content)]


def markdown_row(cells):
    return "| " + " | ".join(cells) + " |"


def format_description(value):
    if not isinstance(value, str) or not value:
        return value
    lines = value.splitlines()
    # Older archives fenced the whole description as text. Unwrap only an identifiable Wiki body.
    opener = FENCE.fullmatch(lines[0]) if lines else None
    if (opener and opener[2].strip().lower() == "text" and lines[-1].strip() == opener[1]
            and any(HEADING.fullmatch(line) for line in lines[1:-1])
            and any(table_cells(line, "||") or BULLET.fullmatch(line) for line in lines[1:-1])):
        lines = lines[1:-1]

    output = []
    bullets = []
    changed = False
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        fence = FENCE.fullmatch(line)
        macro = CODE_BLOCK.fullmatch(line.strip())
        if fence or macro:
            closing = (re.compile(r" {0,3}" + fence[1][0] + "{%d,}[ \t]*" % len(fence[1]))
                       if fence else re.compile(r"\s*\{" + macro[1] + r"\}\s*"))
            start = i
            while i < len(lines) and not closing.fullmatch(lines[i]):
                i += 1
            if macro and i < len(lines) and (not macro[2] or re.fullmatch(r"[\w.+-]+", macro[2])):
                marker = backticks("\n".join(lines[start:i]), 3)
                output.extend([marker + (macro[2] or ""), *lines[start:i], marker])
                changed = True
            else:
                output.extend(lines[start - 1:i + 1])
            i += 1
            continue

        raw = line
        line = macros(raw)
        changed |= line != raw

        header = table_cells(line, "||")
        if header:
            output.extend([markdown_row(header), markdown_row(["---"] * len(header))])
            while i < len(lines):
                cells = table_cells(lines[i], "|")
                if len(cells) != len(header):
                    break
                output.append(markdown_row(cells))
                i += 1
            changed = True
            continue

        heading = HEADING.fullmatch(line)
        if heading:
            line = "#" * int(heading[1]) + " " + heading[2]
            changed = True
        converted = inline(line)
        changed |= converted != line
        bullet = BULLET.fullmatch(converted)
        if bullet:
            bullets.append((len(output), bullet))
        output.append(converted)

    if not changed:
        return value
    # A single '*' is valid Markdown as well. Only normalize lists in recognized Wiki text.
    for index, bullet in bullets:
        output[index] = "  " * (len(bullet[1]) - 1) + "- " + bullet[2]
    return "\n".join(output) + ("\n" if value.endswith(("\n", "\r")) else "")
