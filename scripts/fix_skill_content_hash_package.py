#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DDL_MARKERS = re.compile(r"\b(ALTER\s+TABLE|ADD\s+COLUMN|MODIFY\s+COLUMN|CREATE\s+(TABLE|INDEX)|DROP\s+(TABLE|COLUMN))\b", re.I)
HEX64 = re.compile(r"^[0-9a-f]{64}$")

BACKUP_SUFFIX = ".bak-1070"


def _is_polluted(value: str, content_hash: str) -> bool:
    v = (value or "").strip()
    if not v:
        return False
    if DDL_MARKERS.search(v):
        return True
    if not HEX64.match(v) and not (content_hash or "").strip():
        return True
    return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description="Issue #1070 skill 表污染修复")
    parser.add_argument("--dry-run", action="store_true", help="只扫描报告，不写库")
    args = parser.parse_args()

    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, skill_name, content_hash_package, content_hash FROM skill")
        rows = c.fetchall()
    polluted = [(r[0], r[1], r[2] or "", r[3] or "")
                for r in rows if _is_polluted(r[2], r[3])]
    print(f"skill 表总行数: {len(rows)}，污染行: {len(polluted)}")
    for sid, name, v, _h in polluted[:20]:
        print(f"  polluted id={sid} skill={name} content_hash_package={v[:60]!r}")
    if len(polluted) > 20:
        print(f"  ... 共 {len(polluted)} 行")

    storage = None
    try:
        from src.domains.runtime.storage import get_storage
        storage = get_storage()
    except Exception as e:
        print(f"storage 不可用（跳过哈希重算，仅清洗）: {e}")

    if polluted and not args.dry_run:
        with db_lock:
            c = db.cursor()
            for sid, name, v, _h in polluted:
                fixed_hash = ""
                if storage:
                    try:
                        from src.domains.mgmt.user.db import get_skill_object_key
                        key = get_skill_object_key(sid)
                        if key:
                            data = storage.read_bytes(key)
                            if data:
                                fixed_hash = _sha256_bytes(data)
                    except Exception as e:
                        print(f"  hash recompute failed id={sid}: {e}")
                if fixed_hash:
                    c.execute("UPDATE skill SET content_hash_package=?, content_hash=? WHERE id=?",
                              (fixed_hash, fixed_hash, sid))
                else:
                    c.execute("UPDATE skill SET content_hash_package='' WHERE id=?", (sid,))
            db.commit()
        print(f"已清洗 {len(polluted)} 行（含哈希重算回写）")

    from src.domains.runtime.storage import ZIP_CACHE_DIR, ZIP_CACHE_INDEX
    if not os.path.isfile(ZIP_CACHE_INDEX):
        print("zip 缓存 index.json 不存在，跳过索引重建")
        return
    with open(ZIP_CACHE_INDEX, "r", encoding="utf-8") as f:
        index = json.load(f)
    empty = {k: v for k, v in index.items()
             if isinstance(v, dict) and not (v.get("hash") or "").strip()}
    print(f"index.json 条目: {len(index)}，hash 为空: {len(empty)}")
    if not empty or args.dry_run:
        return
    backup = ZIP_CACHE_INDEX + BACKUP_SUFFIX
    if not os.path.isfile(backup):
        shutil.copy2(ZIP_CACHE_INDEX, backup)
        print(f"旧 index 已备份: {backup}")
    fixed = 0
    for key, entry in empty.items():
        local = os.path.join(ZIP_CACHE_DIR, f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}.zip")
        data = None
        if os.path.isfile(local):
            with open(local, "rb") as f:
                data = f.read()
        elif storage:
            data = storage.read_bytes(key)
        if data:
            entry["hash"] = _sha256_bytes(data)
            fixed += 1
    with open(ZIP_CACHE_INDEX, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False)
    print(f"index.json 已重建：补齐 {fixed}/{len(empty)} 条 hash")

    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, content_hash_package, content_hash FROM skill")
        rest = [r for r in c.fetchall() if _is_polluted(r[1], r[2])]
    print(f"终检：剩余污染行 = {len(rest)}")
    sys.exit(0 if not rest else 2)


if __name__ == "__main__":
    main()
