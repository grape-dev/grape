from __future__ import annotations

from fastapi import HTTPException


def normalize_category_pair(cat_l1_id: int, cat_l2_id: int) -> tuple[int, int]:
    from src.domains.mgmt.user.db import get_category_dict_entry

    l1_id = int(cat_l1_id or 0)
    l2_id = int(cat_l2_id or 0)
    l1 = get_category_dict_entry(l1_id) if l1_id else None
    l2 = get_category_dict_entry(l2_id) if l2_id else None
    if l1_id and (not l1 or int(l1.get("level") or 1) != 1):
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"一级分类 ID {l1_id} 不存在"})
    if l2_id and (not l2 or int(l2.get("level") or 1) != 2):
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"二级分类 ID {l2_id} 不存在"})
    if l2:
        parent_id = int(l2.get("parent_id") or 0)
        if l1 and parent_id != l1_id:
            raise HTTPException(status_code=400, detail={
                "code": 400,
                "message": f"二级分类 {l2_id} 不属于一级分类 {l1_id}"})
        if not l1:
            l1_id = parent_id
            l1 = get_category_dict_entry(l1_id)
            if not l1:
                raise HTTPException(status_code=400, detail={"code": 400, "message": f"二级分类 {l2_id} 的父级不存在"})
    return l1_id, l2_id


def prepare_category_write(cat_l1_id: int, cat_l2_id: int,
                           cur_l1_id: int = 0, cur_l2_id: int = 0,
                           clear: bool = False) -> tuple[int, int]:
    if clear:
        return 0, 0
    l1 = int(cat_l1_id or 0)
    l2 = int(cat_l2_id or 0)
    if not l1 and not l2:
        return int(cur_l1_id or 0), int(cur_l2_id or 0)
    return normalize_category_pair(l1, l2)
