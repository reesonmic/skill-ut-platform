# -*- coding: utf-8 -*-
"""skill 解析器：SKILL.md + assets schema → 契约草稿 + 解析报告。

纪律（方案 v3.0）：class / side_effect / external_writes 等副作用声明必须由作者
人工确认，解析器只给候选与 TODO，绝不推断后直接启用。草稿永远 reviewed: false。
"""
import json
import os
import re
import zipfile

import yaml

# 章节关键词 → 语义槽位
SECTION_KEYWORDS = [
    ("inputs", ("输入", "input")),
    ("steps", ("执行步骤", "执行", "detailed logic", "logic")),
    ("verdict_rules", ("结果判定",)),
    ("outputs", ("输出", "output")),
    ("acceptance", ("验收用例", "验收")),
    ("responsibility", ("触发与职责", "职责")),
]
REQUIRED_HINTS = ("必填", "须", "至少", "required")
FORBIDDEN_RE = re.compile(r"[^。\n]*(?:禁止|不得|不可|不能)[^。\n]*")
SCHEMA_LINK_RE = re.compile(r"assets/[\w\-.]+\.schema\.json")
BACKTICK_RE = re.compile(r"`([^`]+)`")


def _read_skill_md(path, *, include_assets=True):
    """path 为目录或 zip；返回 (skill_code, md_text, assets_dir_or_None, zip_assets)。"""
    if os.path.isdir(path):
        md = os.path.join(path, "SKILL.md")
        if not os.path.isfile(md):
            raise FileNotFoundError(f"{path} 下无 SKILL.md")
        with open(md, encoding="utf-8") as f:
            text = f.read()
        assets = os.path.join(path, "assets")
        return os.path.basename(os.path.normpath(path)), text, assets if os.path.isdir(assets) else None, None
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            mds = [n for n in z.namelist() if os.path.basename(n) == "SKILL.md"]
            if not mds:
                raise FileNotFoundError(f"{path} 内无 SKILL.md")
            md_name = sorted(mds, key=len)[0]
            text = z.read(md_name).decode("utf-8")
            base = os.path.dirname(md_name)
            code = os.path.basename(base) or os.path.splitext(os.path.basename(path))[0]
            assets_prefix = (base + "/assets/") if base else "assets/"
            zassets = {n[len(assets_prefix):]: z.read(n) for n in z.namelist()
                       if include_assets and n.startswith(assets_prefix) and not n.endswith("/")}
            return code, text, None, zassets
    raise ValueError(f"无法识别的 skill 路径: {path}")


def _frontmatter(text):
    m = re.match(r"^\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.S)
    if not m:
        return {}, text
    try:
        fm = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        fm = {}
    return fm if isinstance(fm, dict) else {}, text[m.end():]


def _version(fm):
    metadata = fm.get("metadata")
    for fields in (fm, metadata):
        value = fields.get("version") if isinstance(fields, dict) else None
        if type(value) in (str, int, float) and str(value).strip():
            return str(value).strip()
    return None


def skill_sources(code, package_path=None):
    """版本和输出 Schema 共用的导入包、本地源码查找顺序。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths = [package_path] if package_path else []
    if code and os.path.basename(code) == code and code not in (".", ".."):
        paths.extend(os.path.join(root, base, code)
                     for base in ("skills", "../skills", "../../skill"))
    return paths


def resolve_version(code, package_path=None, fallback=None):
    """优先读取导入包，其次查找本地技能源码。无源码时兼容旧契约。"""
    for path in skill_sources(code, package_path):
        if not os.path.exists(path):
            continue
        try:
            _, text, _, _ = _read_skill_md(path, include_assets=False)
        except (OSError, ValueError, zipfile.BadZipFile):
            continue
        fm, _ = _frontmatter(text)
        return _version(fm) or "未记录"
    return fallback or "未记录"


def extract_sections(body):
    """双策略：编号章节优先，兜底任意层级标题关键词。返回 {slot: {title, text}}。"""
    headings = [(m.start(), m.group(1).strip(), m.group(2).strip())
                for m in re.finditer(r"^(#{1,3})\s+(.+)$", body, re.M)]
    slots = {}

    def assign(title, text):
        low = title.lower()
        for slot, kws in SECTION_KEYWORDS:
            if any(k in low for k in kws):
                existing = slots.get(slot)
                if existing:
                    # 容器标题（如 "# Input"）正文为空时，允许更具体的子标题接管
                    body = existing["text"].split("\n", 1)[1].strip() if "\n" in existing["text"] else ""
                    if body:
                        continue
                slots[slot] = {"title": title, "text": text}
                return

    numbered = [(pos, hashes, title) for pos, hashes, title in headings
                if hashes == "##" and re.match(r"^\d+[\.、]", title)]
    use = numbered if numbered else headings
    for i, (pos, _h, title) in enumerate(use):
        end = use[i + 1][0] if i + 1 < len(use) else len(body)
        assign(title, body[pos:end])
    return slots


def _md_tables(text):
    """抽取 markdown 表格为 [headers, rows...]。"""
    tables = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].strip().startswith("|") and i + 1 < len(lines) \
                and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            headers = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append([c.strip() for c in lines[j].strip().strip("|").split("|")])
                j += 1
            tables.append((headers, rows))
            i = j
        else:
            i += 1
    return tables


def _infer_type(name, usage):
    if name.startswith("是否"):
        return "boolean", None
    vals = re.findall(r"全量|增量", usage)
    if "同步方式" in name and vals:
        return "enum", ["全量", "增量"]
    if "环境" in name and ("DEV" in usage or "PROD" in usage):
        return "enum", ["DEV", "PROD"]
    if name in ("字段列表", "files", "include"):
        return "array", None
    return "string", None


def _cell_names(cell):
    """单元格 → 字段名候选：优先反引号标识，否则按 、，/ 拆分中文短语。"""
    names = BACKTICK_RE.findall(cell)
    if names:
        return [n.strip() for n in names]
    parts = re.split(r"[、，,/]| 或 ", cell)
    return [p.strip().strip("`* ") for p in parts if 0 < len(p.strip()) <= 20]


def extract_inputs(section):
    """输入章节 → 候选列表。required 推断一律 low 置信度，条件必填交人工。"""
    candidates, notes = [], []
    if not section:
        return candidates, ["未找到输入章节，inputs 需人工填写"]
    for headers, rows in _md_tables(section["text"]):
        if len(headers) >= 3 and "操作" in headers[0]:
            # jira 型按操作表：v1 只记录，候选取各操作必填列的并集
            notes.append("输入表按操作分行（多操作技能）：v1 契约按主操作展开，"
                         "条件必填须人工确认；按操作拆分契约放 v2")
            ops = []
            for row in rows:
                ops += BACKTICK_RE.findall(row[0])
            if ops:
                candidates.append({"name": "action", "type": "enum", "values": ops,
                                   "required": True, "confidence": "low",
                                   "note": "操作枚举取自输入表第一列"})
            seen = set()
            for row in rows:
                for tok in _cell_names(row[1]):
                    if tok not in seen:
                        seen.add(tok)
                        candidates.append({"name": tok, "type": "string",
                                           "required": False, "confidence": "low",
                                           "note": "按操作条件必填，待人工确认"})
            continue
        # 两列「输入|用法」型
        for row in rows:
            if len(row) < 2:
                continue
            usage = row[1]
            required = any(h in usage for h in REQUIRED_HINTS)
            if "或" in row[0] or "二选一" in usage or "至少" in usage:
                notes.append(f"条件必填待人工确认：{row[0]} —— {usage[:60]}")
            for name in _cell_names(row[0]):
                if not name or len(name) > 40:
                    continue
                typ, values = _infer_type(name, usage)
                c = {"name": name, "type": typ, "required": bool(required),
                     "confidence": "low"}
                if values:
                    c["values"] = values
                candidates.append(c)
    if not candidates:
        # 无表格兜底：输入章节中的加粗字段名（如 **需求内容**）
        for m in re.finditer(r"\*\*([^*]{2,20})\*\*", section["text"]):
            candidates.append({"name": m.group(1), "type": "string",
                               "required": True, "confidence": "low",
                               "note": "取自输入章节加粗字段"})
    if not candidates:
        notes.append("输入章节无表格也无加粗字段，inputs 需人工填写")
    return candidates, notes


def _resolve_ref(schema, ref):
    """解析本地 $ref（#/$defs/x 或 #/definitions/x）。"""
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return {}
    node = schema
    for part in ref[2:].split("/"):
        node = (node or {}).get(part)
        if node is None:
            return {}
    return node if isinstance(node, dict) else {}


def _schema_required_keys(schema):
    """must_contain 候选：顶层 required → oneOf/anyOf 分支（含 $ref 解引用，取最长且非 error）
    → properties 键集。"""
    req = schema.get("required")
    if req:
        return list(req), "required"
    branches = []
    for b in (schema.get("oneOf") or schema.get("anyOf") or []):
        if "$ref" in b:
            target = _resolve_ref(schema, b["$ref"])
            name = b["$ref"].rsplit("/", 1)[-1]
            branches.append((name, target.get("required") or []))
        else:
            branches.append(("", b.get("required") or []))
    branches = [(n, r) for n, r in branches if r and n != "error"]
    if branches:
        name, keys = max(branches, key=lambda x: len(x[1]))
        return list(keys), f"oneOf 分支 {name or '?'} 的 required"
    props = schema.get("properties") or {}
    if props:
        return list(props)[:12], "properties 键集（弱候选）"
    return [], None


def extract_outputs(section, assets_dir, zip_assets, body=""):
    """输出章节 + assets schema → outputs 草稿。schema 链接全文扫描，输出章节优先。"""
    schemas = {}
    if assets_dir:
        for fn in os.listdir(assets_dir):
            if fn.endswith(".schema.json"):
                with open(os.path.join(assets_dir, fn), encoding="utf-8") as f:
                    schemas["assets/" + fn] = json.load(f)
    elif zip_assets:
        for fn, data in zip_assets.items():
            if fn.endswith(".schema.json"):
                try:
                    schemas["assets/" + fn] = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
    text = section["text"] if section else ""
    in_sec = SCHEMA_LINK_RE.findall(text)
    linked = in_sec + [l for l in SCHEMA_LINK_RE.findall(body) if l not in in_sec]

    def score(link):
        # 输出类 schema 优先于输入类（requirement/request/handoff 是输入模板）
        if "result" in link:
            return 0
        if "solution" in link:
            return 1
        if any(k in link for k in ("requirement", "request", "handoff", "input")):
            return 3
        return 2

    chosen = None
    for link in sorted(dict.fromkeys(linked), key=score):
        if link in schemas:
            chosen = link
            break
    if not chosen:
        for link in sorted(schemas, key=score):
            chosen = link
            break
    out = {"kind": "text", "must_contain": [], "confidence": "low"}
    notes = []
    if chosen:
        out["schema"] = chosen
        keys, origin = _schema_required_keys(schemas[chosen])
        out["must_contain"] = keys
        out["confidence"] = "medium" if origin == "required" else "low"
        notes.append(f"输出 schema: {chosen}（must_contain 候选来源：{origin or '无，须人工'}）")
    else:
        notes.append("未找到输出 schema，must_contain 需人工填写")
    if re.search(r"另存.*\.md|产出目录.*\.md", text):
        notes.append("检测到节点日志 md 产出：如需 kind: file 请人工确认 file_patterns")
    return out, notes, schemas


def extract_acceptance(section):
    if not section:
        return [], ["无验收用例章节，需作者补充"]
    items = [m.group(1).strip() for m in
             re.finditer(r"^[-*]\s+(.+)$", section["text"], re.M)]
    return items, [] if items else ["验收用例章节为空"]


def extract_forbidden(body):
    out = []
    for m in FORBIDDEN_RE.finditer(body):
        s = m.group(0).strip().lstrip("-*# ").strip()
        if 6 <= len(s) <= 120 and s not in out:
            out.append(s)
    return out[:20]


def parse_skill(path):
    code, text, assets_dir, zip_assets = _read_skill_md(path)
    fm, body = _frontmatter(text)
    sections = extract_sections(body)
    inputs, in_notes = extract_inputs(sections.get("inputs"))
    outputs, out_notes, schemas = extract_outputs(sections.get("outputs"), assets_dir, zip_assets, body)
    acceptance, acc_notes = extract_acceptance(sections.get("acceptance"))
    forbidden = extract_forbidden(body)
    return {
        "skill_code": fm.get("name", code),
        "skill_name": fm.get("name", code),
        "skill_version": _version(fm) or "未记录",
        "description": fm.get("description", ""),
        "sections_found": {k: v["title"] for k, v in sections.items()},
        "inputs": inputs,
        "outputs": outputs,
        "acceptance": acceptance,
        "forbidden_candidates": forbidden,
        "schemas": sorted(schemas),
        "notes": in_notes + out_notes + acc_notes,
        "source_path": path,
    }


TODO_FIELDS = ["class", "side_effect", "employee.bound/unbound", "external_writes",
               "budget（建议值已给，须确认）", "fixtures 三样本（骨架已给，须填真实值）",
               "systems", "owner", "risk", "priority", "cleanup"]


def emit_draft(parsed, out_dir):
    """写 <code>.draft.yaml + <code>.parse.md。永不覆盖 reviewed:true 的正式契约。"""
    code = parsed["skill_code"]
    final = os.path.join(out_dir, f"{code}.yaml")
    if os.path.isfile(final):
        with open(final, encoding="utf-8") as f:
            existing = yaml.safe_load(f) or {}
        if existing.get("reviewed"):
            return None, None, f"跳过：{final} 已评审，不覆盖"
    os.makedirs(out_dir, exist_ok=True)
    draft = {
        "skill_code": code,
        "skill_name": parsed["skill_name"],
        "skill_version": parsed["skill_version"],
        "contract_version": "0.1-draft",
        "class": "TODO",                    # 必须作者声明: R/G/W/C/O
        "side_effect": "TODO",              # 与 class 自洽: none/file_only/business_write/external_ingest
        "owner": "TODO",
        "risk": "TODO",
        "priority": "TODO",
        "reviewed": False,
        "systems": ["TODO"],
        "employee": {"bound": "TODO", "unbound": "TODO"},
        "inputs": [{k: v for k, v in c.items() if k not in ("confidence", "note")}
                   for c in parsed["inputs"]] or [{"name": "TODO", "type": "string", "required": True}],
        "outputs": {k: v for k, v in parsed["outputs"].items() if k != "confidence"},
        "external_writes": [],
        "forbidden": parsed["forbidden_candidates"],
        "budget": {"max_total_tokens": 2000000, "max_duration_sec": 1500},
        "fixtures": {
            "normal": {"TODO": "最小合法输入"},
            "empty_result": {"TODO": "参数合法但确实查不到"},
            "dependency_down": {"TODO": "指向不存在的系统/项目"},
        },
        "cleanup": {"strategy": "TODO", "prefix": "ut_"},
    }
    draft_path = os.path.join(out_dir, f"{code}.draft.yaml")
    header = ("# 契约草稿（skillut parse 自动生成）—— reviewed: false，禁止真实执行\n"
              "# 人工必补项见同名 .parse.md；补全并评审后改名 <code>.yaml 并置 reviewed: true\n")
    with open(draft_path, "w", encoding="utf-8") as f:
        f.write(header)
        yaml.safe_dump(draft, f, allow_unicode=True, sort_keys=False)

    lines = [f"# 解析报告：{code}", "",
             f"技能版本：{parsed['skill_version']}",
             f"来源：`{parsed['source_path']}`", "",
             "## 章节命中", ""]
    for slot, title in parsed["sections_found"].items():
        lines.append(f"- {slot}: {title}")
    lines += ["", "## 输入候选（置信度均为 low，required 须人工确认）", ""]
    for c in parsed["inputs"]:
        extra = f"，{c['note']}" if c.get("note") else ""
        lines.append(f"- `{c['name']}` type={c['type']} required={c['required']}{extra}")
    lines += ["", "## 输出", "",
              f"- schema: {parsed['outputs'].get('schema', '无')}",
              f"- must_contain 候选: {parsed['outputs']['must_contain']}", "",
              "## 验收用例（可转 fixtures 参考）", ""]
    lines += [f"- {a}" for a in parsed["acceptance"]] or ["- 无"]
    lines += ["", "## 禁止项候选（散落正文抽取，须人工筛选）", ""]
    lines += [f"- {s}" for s in parsed["forbidden_candidates"]] or ["- 无"]
    lines += ["", "## 解析备注", ""]
    lines += [f"- {n}" for n in parsed["notes"]] or ["- 无"]
    lines += ["", "## 人工必补清单（TODO）", ""]
    lines += [f"- {t}" for t in TODO_FIELDS]
    report_path = os.path.join(out_dir, f"{code}.parse.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return draft_path, report_path, None