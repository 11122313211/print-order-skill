#!/usr/bin/env python3
"""对齐检查/同步：print-order-skill 的引擎包快照 ↔ PrintOps 上游仓库。

用法:
    python sync_upstream.py [--upstream <PrintOps 路径>] [--working-tree | --head] [--apply]

不带 --apply 时只做对齐检查，发现漂移即退出码 1（可作发布门禁）：
- 上游 HEAD / VERSION / upstreamState / snapshotDigest 与 SOURCE_INFO.txt 是否一致；
- 快照包文件（printops/scripts/printops/**/*.py）与费率卡正文逐字比对（行尾归一化）；
- AST 传递依赖闭包检查：核心模块 import 的 printops.* 本地模块是否完整、无残留旧文件。

--working-tree 模式读取上游工作区磁盘文件（支持包含未提交改进的快照，在 SOURCE_INFO.txt
标记 upstreamState: dirty 与 snapshotDigest）；未传 --working-tree/--head 且只读检查时，
自动按 SOURCE_INFO.txt 记录的 upstreamState 选择对应比对模式。
--apply 时重新蒸馏漂移文件（加基线头注释）、清理旧版扁平模块与退闭包残留、重写
SOURCE_INFO.txt。printops_cli.py / pdf_scanner.py / SKILL.md 是 skill 自有文件，同步永不触碰。
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent
SCRIPTS = REPO / "printops" / "scripts"
PKG_DST = SCRIPTS / "printops"
SOURCE_INFO = SCRIPTS / "SOURCE_INFO.txt"
RATE_CARD_REL = "rate_cards/cn-local-reference.json"
SOURCE_REPO = "https://github.com/11122313211/PrintOps"

CORE_MODULES = (
    "printops/domain/nlu.py",
    "printops/domain/order_model.py",
    "printops/domain/order_contract.py",
    "printops/domain/knowledge.py",
    "printops/domain/perception_candidates.py",
    "printops/tools/registry.py",
    "printops/pricing/simulator.py",
    "printops/supplier/adapters.py",
)

LEGACY_FLAT_FILES = (
    "domain_vocab.py",
    "measurement_model.py",
    "nlu.py",
    "order_model.py",
    "pricing_engine.py",
    "pricing_schema.py",
    "product_knowledge.py",
    "supplier_adapters.py",
    "supplier_connectors.py",
    "supplier_contract.py",
    "tools.py",
    "unit_normalizer.py",
)

HEADER_LINE = "# PrintOps v{version} snapshot (upstream 11122313211/PrintOps@{sha}, synced {today}).\n"


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def git(upstream: Path, *args: str, allow_fail: bool = False) -> str | None:
    out = subprocess.run(
        ["git", "-C", str(upstream), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if out.returncode != 0:
        if allow_fail:
            return None
        fail(f"git -C {upstream} {' '.join(args)} 失败：{out.stderr.strip()}")
    return out.stdout


def normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n")


def upstream_head(upstream: Path) -> str:
    out = git(upstream, "rev-parse", "--short", "HEAD")
    assert out is not None
    return out.strip()


def upstream_version(upstream: Path, use_working_tree: bool) -> str:
    if use_working_tree:
        return (upstream / "VERSION").read_text(encoding="utf-8").strip()
    out = git(upstream, "show", "HEAD:VERSION")
    assert out is not None
    return out.strip()


def upstream_file_exists(upstream: Path, relpath: str, use_working_tree: bool) -> bool:
    if use_working_tree:
        return (upstream / relpath).is_file()
    return git(upstream, "cat-file", "-e", f"HEAD:{relpath}", allow_fail=True) is not None


def read_upstream(upstream: Path, relpath: str, use_working_tree: bool) -> str:
    if use_working_tree:
        target = upstream / relpath
        if not target.is_file():
            fail(f"上游工作区缺少文件：{target}")
        return normalize(target.read_text(encoding="utf-8"))
    out = git(upstream, "show", f"HEAD:{relpath}")
    assert out is not None
    return normalize(out)


def _ensure_package_inits(upstream: Path, relpath: str, files: set[str], use_working_tree: bool) -> None:
    parts = Path(relpath).parts
    for depth in range(1, len(parts)):
        init_rel = Path(*parts[:depth], "__init__.py").as_posix()
        if init_rel.startswith("printops/") and upstream_file_exists(upstream, init_rel, use_working_tree):
            files.add(init_rel)


def snapshot_set(upstream: Path, use_working_tree: bool) -> set[str]:
    """核心模块 + AST 传递 import 闭包 + 所属包 __init__.py。"""
    files: set[str] = set()
    queue = list(CORE_MODULES)
    while queue:
        relpath = queue.pop()
        if relpath in files:
            continue
        blob = read_upstream(upstream, relpath, use_working_tree)
        files.add(relpath)
        _ensure_package_inits(upstream, relpath, files, use_working_tree)
        try:
            tree = ast.parse(blob, filename=relpath)
        except SyntaxError as exc:
            fail(f"解析上游模块失败（{relpath}）：{exc}")
        deps: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("printops"):
                deps.append(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        deps.append(f"{node.module}.{alias.name}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("printops"):
                        deps.append(alias.name)
        for mod in dict.fromkeys(deps):
            cand_file = mod.replace(".", "/") + ".py"
            if upstream_file_exists(upstream, cand_file, use_working_tree):
                if cand_file not in files:
                    queue.append(cand_file)
            else:
                cand_init = mod.replace(".", "/") + "/__init__.py"
                if upstream_file_exists(upstream, cand_init, use_working_tree) and cand_init not in files:
                    files.add(cand_init)
    return files


def compute_digest(upstream: Path, wanted: set[str], use_working_tree: bool) -> str:
    hasher = hashlib.sha256()
    targets = sorted(wanted)
    if upstream_file_exists(upstream, RATE_CARD_REL, use_working_tree):
        targets.append(RATE_CARD_REL)
    for relpath in targets:
        blob = read_upstream(upstream, relpath, use_working_tree)
        hasher.update(relpath.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(blob.encode("utf-8"))
        hasher.update(b"\0")
    return f"sha256:{hasher.hexdigest()[:16]}"


def detect_dirty_subset(upstream: Path, wanted: set[str]) -> bool:
    targets = sorted(wanted)
    if (upstream / RATE_CARD_REL).is_file():
        targets.append(RATE_CARD_REL)
    for relpath in targets:
        wt_blob = read_upstream(upstream, relpath, use_working_tree=True)
        head_raw = git(upstream, "show", f"HEAD:{relpath}", allow_fail=True)
        if head_raw is None or normalize(head_raw) != wt_blob:
            return True
    return False


def skill_body(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").split("\n")
    return normalize("\n".join(lines[1:]))  # 首行是基线头注释


def parse_baseline() -> dict[str, str]:
    text = SOURCE_INFO.read_text(encoding="utf-8")
    result: dict[str, str] = {}
    for key in ("upstreamVersion", "upstreamCommit", "upstreamState", "snapshotDigest"):
        match = re.search(rf"^{key}:\s*(\S+)", text, re.M)
        if match:
            result[key] = match.group(1)
    if "upstreamVersion" not in result or "upstreamCommit" not in result:
        fail(f"{SOURCE_INFO} 缺少 upstreamVersion/upstreamCommit 记录")
    result.setdefault("upstreamState", "clean")
    return result


def check(upstream: Path, do_sync: bool, mode: str) -> int:
    baseline = parse_baseline()
    if mode == "auto":
        use_working_tree = baseline.get("upstreamState") == "dirty"
    else:
        use_working_tree = mode == "working-tree"

    head = upstream_head(upstream)
    version = upstream_version(upstream, use_working_tree)
    wanted = snapshot_set(upstream, use_working_tree)
    is_dirty = detect_dirty_subset(upstream, wanted) if use_working_tree else False
    state_label = "dirty" if is_dirty else "clean"
    digest = compute_digest(upstream, wanted, use_working_tree)

    print(f"上游 {upstream}（模式：{'working-tree' if use_working_tree else 'HEAD'}）")
    print(
        f"  上游 {head}（v{version}, {state_label}, {digest}）｜"
        f"快照基线 {baseline['upstreamCommit']}（v{baseline['upstreamVersion']}, "
        f"{baseline['upstreamState']}, {baseline.get('snapshotDigest', '未记录')}）"
    )

    drift = (
        head != baseline["upstreamCommit"]
        or version != baseline["upstreamVersion"]
        or state_label != baseline["upstreamState"]
        or (baseline.get("snapshotDigest") not in (None, digest))
    )
    print(f"  基线{'漂移' if drift else '一致'}")

    missing_files = sorted(rel for rel in wanted if not (SCRIPTS / rel).is_file())
    if missing_files:
        print(f"  闭包缺文件：{', '.join(missing_files)}")
        drift = True

    existing_pkg_files = {
        p.relative_to(SCRIPTS).as_posix()
        for p in (PKG_DST.rglob("*.py") if PKG_DST.is_dir() else [])
        if "__pycache__" not in p.parts
    }
    stale_pkg_files = sorted(existing_pkg_files - wanted)
    if stale_pkg_files:
        print(f"  包内冗余旧文件：{', '.join(stale_pkg_files)}")
        drift = True

    legacy_leftovers = sorted(name for name in LEGACY_FLAT_FILES if (SCRIPTS / name).is_file())
    if legacy_leftovers:
        print(f"  遗留旧版扁平模块：{', '.join(legacy_leftovers)}")
        drift = True

    changed: list[str] = []
    for rel in sorted(wanted):
        local = SCRIPTS / rel
        if not local.is_file():
            continue
        want = read_upstream(upstream, rel, use_working_tree)
        if skill_body(local) != want:
            changed.append(rel)
    if changed:
        print(f"  正文漂移：{', '.join(changed)}")
        drift = True

    card_local = SCRIPTS / RATE_CARD_REL
    if upstream_file_exists(upstream, RATE_CARD_REL, use_working_tree):
        want_card = read_upstream(upstream, RATE_CARD_REL, use_working_tree)
        if not card_local.is_file() or normalize(card_local.read_text(encoding="utf-8")) != want_card:
            print(f"  费率卡漂移：{RATE_CARD_REL}")
            drift = True

    if not drift:
        print(f"对齐：快照包（{len(wanted)} 文件）与费率卡逐字一致，闭包完整。")
        return 0

    if not do_sync:
        flag = " --working-tree" if use_working_tree else ""
        print(
            f"存在漂移：运行 `python sync_upstream.py{flag} --apply` 重新蒸馏，"
            "随后必须运行 tests/smoke_test.py 与 publish.sh 全链路冒烟。"
        )
        return 1
    return sync(upstream, wanted, version, head, is_dirty, digest, use_working_tree)


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_dir() and path.name == "__pycache__":
            shutil.rmtree(path, ignore_errors=True)
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()


def sync(
    upstream: Path,
    wanted: set[str],
    version: str,
    head: str,
    is_dirty: bool,
    digest: str,
    use_working_tree: bool,
) -> int:
    sha_label = f"{head}-dirty" if is_dirty else head
    state_label = "dirty" if is_dirty else "clean"
    header = HEADER_LINE.format(version=version, sha=sha_label, today=date.today().isoformat())

    # 清理旧版扁平快照文件与缓存
    for legacy in LEGACY_FLAT_FILES:
        target = SCRIPTS / legacy
        if target.is_file():
            target.unlink()
            print(f"  已移除旧版扁平模块 {legacy}")
    pycache_root = SCRIPTS / "__pycache__"
    if pycache_root.is_dir():
        shutil.rmtree(pycache_root, ignore_errors=True)

    # 写入新包闭包
    for rel in sorted(wanted):
        blob = read_upstream(upstream, rel, use_working_tree)
        dst = SCRIPTS / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(header + blob + "\n", encoding="utf-8", newline="\n")
        print(f"  已蒸馏 {rel}")

    # 清理包内退闭包残留文件
    if PKG_DST.is_dir():
        for path in sorted(PKG_DST.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(SCRIPTS).as_posix()
            if rel not in wanted:
                path.unlink()
                print(f"  已清理退闭包文件 {rel}")
        _prune_empty_dirs(PKG_DST)

    # 同步费率卡
    card_local = SCRIPTS / RATE_CARD_REL
    if upstream_file_exists(upstream, RATE_CARD_REL, use_working_tree):
        card_local.parent.mkdir(parents=True, exist_ok=True)
        card_blob = read_upstream(upstream, RATE_CARD_REL, use_working_tree)
        card_local.write_text(card_blob + "\n", encoding="utf-8", newline="\n")
        print(f"  已同步 {RATE_CARD_REL}")

    # 从刚蒸馏的包快照读取真实知识版本与价卡版本
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    for mod_name in [name for name in sys.modules if name == "printops" or name.startswith("printops.")]:
        del sys.modules[mod_name]
    knowledge_mod = importlib.import_module("printops.domain.knowledge")
    non_init_files = sorted(rel for rel in wanted if not rel.endswith("/__init__.py"))
    init_files = sorted(rel for rel in wanted if rel.endswith("/__init__.py"))

    SOURCE_INFO.write_text(
        f"sourceRepo: {SOURCE_REPO}\n"
        f"upstreamVersion: {version}\n"
        f"upstreamCommit: {head}\n"
        f"upstreamState: {state_label}\n"
        f"snapshotDigest: {digest}\n"
        f"syncedAt: {date.today().isoformat()}\n"
        f"knowledgeVersion: {knowledge_mod.KNOWLEDGE_VERSION}\n"
        f"priceModelVersion: {knowledge_mod.PRICE_MODEL_VERSION}\n"
        "files:\n"
        + "".join(f"  - {rel}\n" for rel in non_init_files)
        + "packageInits:\n"
        + "".join(f"  - {rel}\n" for rel in init_files)
        + f"data:\n  - {RATE_CARD_REL}\n"
        "note: 以上 printops/ 包快照与费率卡来自上游 PrintOps（仅 .py 首行加基线注释，逻辑零改动）；\n"
        "  集合 = 核心领域/计价/模拟器/工具/供应商模块 + AST 传递 import 闭包（由 sync_upstream.py 自动推导）；\n"
        "  保留 scripts/printops/ 包目录使 printops/runtime/paths.py 自动解析同级 rate_cards/cn-local-reference.json。\n"
        "  其余文件（printops_cli.py、pdf_scanner.py、SKILL.md、examples/）为 skill 自有代码。\n"
        "license: GNU AGPL-3.0 (AGPL-3.0-or-later，与上游 https://github.com/11122313211/PrintOps 保持一致)；\n"
        "  品类口径参考盛大印刷公开产品导航（sd2000.com）等公开信息整理。\n"
        "syncCheck: 运行 python sync_upstream.py（工作区基线自动按 --working-tree 比对，上游提交后可切 --head --apply）；\n"
        "  同步后必须运行 validate-skills.py 与 tests/smoke_test.py 全链路冒烟。\n",
        encoding="utf-8",
        newline="\n",
    )
    print(
        f"  SOURCE_INFO.txt → v{version}@{sha_label}（{len(non_init_files)} 模块 + "
        f"{len(init_files)} 个 __init__.py，{digest}）"
    )
    print("同步完成。必须运行 validate-skills.py、tests/smoke_test.py 与 publish.sh 做全链路冒烟。")
    return 0


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    default_upstream = Path(os.environ.get("PRINTOPS_UPSTREAM") or (REPO.parent / "PrintOps-main"))
    parser.add_argument(
        "--upstream",
        type=Path,
        default=default_upstream,
        help=f"PrintOps 上游仓库路径（默认 {default_upstream}，可用环境变量 PRINTOPS_UPSTREAM 覆盖）",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--working-tree",
        action="store_true",
        help="从上游工作区磁盘读取文件（支持含未提交改进的快照，标注 upstreamState: dirty）",
    )
    mode_group.add_argument(
        "--head",
        action="store_true",
        help="强制从上游 git HEAD 读取提交快照（忽略工作区未提交修改）",
    )
    parser.add_argument("--apply", action="store_true", help="重新蒸馏漂移文件并更新基线记录")
    args = parser.parse_args()
    upstream = Path(args.upstream)
    if not (upstream / ".git").is_dir():
        fail(f"上游仓库不存在：{upstream}")
    if args.working_tree:
        mode = "working-tree"
    elif args.head:
        mode = "head"
    else:
        mode = "head" if args.apply else "auto"
    return check(upstream, args.apply, mode)


if __name__ == "__main__":
    raise SystemExit(main())
