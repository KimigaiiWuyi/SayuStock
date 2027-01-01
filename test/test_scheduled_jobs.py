"""确保 SayuStock 全部定时任务均声明固定且唯一的 id 与 replace_existing=True。"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "SayuStock"


def _resolve_constant(node: ast.AST, module_constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in module_constants:
        return module_constants[node.id]
    return None


def _collect_scheduled_jobs() -> list[tuple[str, str, str | None, bool]]:
    jobs: list[tuple[str, str, str | None, bool]] = []
    for py_file in sorted(PACKAGE_ROOT.rglob("*.py")):
        if "Kronos" in py_file.parts:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        constants: dict[str, str] = {}
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                constants[stmt.targets[0].id] = stmt.value.value

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                func = dec.func
                if not (isinstance(func, ast.Attribute) and func.attr == "scheduled_job"):
                    continue
                kw = {k.arg: k.value for k in dec.keywords if k.arg is not None}
                job_id = _resolve_constant(kw["id"], constants) if "id" in kw else None
                replace_node = kw.get("replace_existing")
                replace_existing = isinstance(replace_node, ast.Constant) and replace_node.value is True
                rel = py_file.relative_to(PACKAGE_ROOT.parent).as_posix()
                jobs.append((rel, node.name, job_id, replace_existing))
    return jobs


def test_all_scheduled_jobs_declare_unique_id_and_replace_existing() -> None:
    jobs = _collect_scheduled_jobs()
    assert len(jobs) >= 8

    missing_id = [f"{path}:{fn}" for path, fn, job_id, _ in jobs if not job_id]
    assert not missing_id, f"定时任务缺少固定 id: {missing_id}"

    missing_replace = [f"{path}:{fn}" for path, fn, _, rep in jobs if not rep]
    assert not missing_replace, f"定时任务缺少 replace_existing=True: {missing_replace}"

    ids = [job_id for _, _, job_id, _ in jobs if job_id is not None]
    assert len(ids) == len(set(ids)), f"定时任务存在重复 id: {ids}"
