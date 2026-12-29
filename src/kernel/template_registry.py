from __future__ import annotations


def extract_local_template_ids(data: dict) -> list[str]:
    if not isinstance(data, dict):
        raise ValueError("registry root must be a JSON object")
    ids: list[str] = []
    for category in data.get("categories", []) or []:
        if not isinstance(category, dict):
            continue
        for template in category.get("templates", []) or []:
            if not isinstance(template, dict) or template.get("source") != "local":
                continue
            template_id = template.get("id") or template.get("default_repo_name")
            if template_id and template_id not in ids:
                ids.append(template_id)
    return ids
