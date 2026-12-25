import re, os, yaml

FORBIDDEN_EXTS = {".exe", ".bat", ".jar", ".class", ".so", ".dll", ".bin", ".msi", ".apk"}
SCRIPT_EXTS = {".py", ".sh", ".js", ".mjs", ".ts", ".pl", ".rb", ".go", ".rs", ".ps1"}
ALLOWED_REF_EXTS = {".md", ".txt", ".json", ".yaml", ".yml"}
REQUIRED_SECTIONS = ["## 场景", "## 知识", "## 步骤"]
PROJECT_SKILLS = {"pr", "issue", "implementation", "build-debug", "deploy-guard",
                  "incident-triage", "changelog-gen", "chat", "cloud-deploy", "im-notify", "agent"}


def parse_skill_frontmatter(skill_dir: str) -> dict:
    result = {"name": "", "description": "", "version": ""}
    skill_path = os.path.join(skill_dir, "SKILL.md")
    if not os.path.exists(skill_path):
        return result
    try:
        with open(skill_path, encoding="utf-8") as f:
            content = f.read()
        parts = content.split("---", 2)
        if len(parts) < 3:
            return result
        fm = yaml.safe_load(parts[1])
        if isinstance(fm, dict):
            result["name"] = str(fm.get("name", ""))
            result["description"] = str(fm.get("description", "")).strip()
            result["version"] = str(fm.get("version", ""))
    except Exception:
        pass
    return result


def validate_skill(upload_dir: str, skill_name: str) -> list[str]:
    errors = []

    skill_path = os.path.join(upload_dir, "SKILL.md")
    if not os.path.exists(skill_path):
        return ["缺少 SKILL.md 文件"]

    with open(skill_path, encoding="utf-8") as f:
        content = f.read()

    parts = content.split("---", 2)
    if len(parts) < 3:
        errors.append("缺少 YAML Front Matter（--- 分隔）")
        return errors

    try:
        fm = yaml.safe_load(parts[1])
    except Exception as e:
        errors.append(f"Front Matter 解析失败: {e}")
        return errors

    if not isinstance(fm, dict):
        errors.append("Front Matter 必须是一个对象")
        return errors

    name_val = str(fm.get("name", ""))
    if not re.match(r"^[a-z0-9-]+$", name_val):
        errors.append("name 字段仅允许小写字母、数字、连字符")
    if name_val != skill_name:
        errors.append(f"name（{name_val}）与目录名（{skill_name}）不一致")

    version = str(fm.get("version", "")).strip()
    if version and not re.match(r"^v?\d+(\.\d+){0,2}$", version):
        errors.append("version 字段必须符合版本号格式（x / x.y / x.y.z，兼容 v 前缀）")

    desc = str(fm.get("description", "")).strip()
    if not desc:
        errors.append("description 字段不能为空")
    elif len(desc) > 2048:
        errors.append("description 字段不超过 2048 字")

    if name_val in PROJECT_SKILLS:
        errors.append(f"技能名「{name_val}」与项目级技能冲突，请换一个名称")

    forbidden_files: list[str] = []
    unsupported_files: list[str] = []
    allowed = " ".join(sorted(ALLOWED_REF_EXTS | SCRIPT_EXTS))
    for root, dirs, files in os.walk(upload_dir):
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in FORBIDDEN_EXTS:
                forbidden_files.append(f)
            elif ext not in ALLOWED_REF_EXTS and ext not in SCRIPT_EXTS and ext not in ("", ".md", ".yaml", ".yml", ".json", ".txt"):
                unsupported_files.append(f)
    if forbidden_files:
        errors.append(
            f"不允许上传可执行文件，共 {len(forbidden_files)} 个: {', '.join(forbidden_files)}"
        )
    if unsupported_files:
        errors.append(
            f"不支持的文件类型，共 {len(unsupported_files)} 个: {', '.join(unsupported_files)}"
            f"；支持的文件格式：{allowed}"
        )

    return errors
