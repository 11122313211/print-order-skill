#!/usr/bin/env python3
"""printops skill 全链路冒烟与回归测试（零依赖，纯标准库）。

独立运行:
    python tests/smoke_test.py          # 退出码 0 = 全部通过，1 = 有失败

覆盖范围：
- catalog（18 品类、知识版本 2026.11.21、Schema 3.0 费率卡 2026.12.04）
- 完整订单流 + 字段治理（paper 镜像联动、review、quote、MD/JSON/CSV 多格式交接、
  CSV 公式注入转义、本地 confirm --order、改单后 stale 过期检测、reset）
- Schema 3.0 新增条件计价品类（纸杯 / 联单 / PVC 展板）
- 只读 simulate（阶梯档位、性价比拐点 sweetSpot、What-If 差额、订单文件零写入）
- 否定改单与墓碑机制（ingest 否定、clear、reject、confirm --field、防低置信重填）
- 行业风险规则（书脊/奇偶/折页爆裂/几何校验）
- 深度 PDF 预检（zlib 压缩 /ObjStm 本地解压、页数跨字段比对、奇数页预警、
  3mm 实测出血与画册三边订口出血豁免、低清图与 RGB 线索、回写 review/handoff）
- 多产品拆单、terms 术语解释、v1 状态文件向后兼容与路径边界守卫
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import zlib

REPO = pathlib.Path(__file__).resolve().parent.parent
CLI = REPO / "printops" / "scripts" / "printops_cli.py"

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    status = "ok" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f"：{detail}" if detail and not condition else ""))
    if not condition:
        failures.append(label)


def run_cli(cwd: pathlib.Path, *args: str, expect_ok: bool = True) -> dict:
    out = subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if expect_ok:
        assert out.returncode == 0, (args, out.stdout, out.stderr)
    else:
        assert out.returncode != 0, (args, "expected non-zero exit code", out.stdout)
    return json.loads(out.stdout)


def _build_synthetic_objstm_pdf(
    page_count: int = 3,
    *,
    gutter_three_side_bleed: bool = False,
    include_low_res_image: bool = True,
) -> bytes:
    """构造真实含 zlib 压缩 /Type /ObjStm 的合法测试 PDF（零第三方依赖）。"""
    # A4 = 595.28 x 841.89 pt; 3mm = 8.504 pt
    if gutter_three_side_bleed:
        # 左侧订口边 0mm 出血，其余三边 3mm 出血
        media = "[0 0 603.78 858.90]"
        trim = "[0 8.50 595.28 850.39]"
        bleed = "[0 0 603.78 858.90]"
    else:
        media = "[0 0 612.28 858.90]"
        trim = "[8.50 8.50 603.78 850.39]"
        bleed = "[0 0 612.28 858.90]"

    kids = " ".join(f"{10 + i} 0 R" for i in range(page_count))
    objs: list[tuple[int, str]] = [
        (1, "<< /Type /Catalog /Pages 2 0 R >>"),
        (2, f"<< /Type /Pages /Count {page_count} /Kids [ {kids} ] >>"),
    ]
    for i in range(page_count):
        objs.append(
            (
                10 + i,
                f"<< /Type /Page /Parent 2 0 R /MediaBox {media} /TrimBox {trim} "
                f"/BleedBox {bleed} /Resources << /ColorSpace << /CS1 /DeviceRGB >> >> >>",
            )
        )
    if include_low_res_image:
        objs.append(
            (
                50,
                "<< /Type /XObject /Subtype /Image /Width 200 /Height 280 /ColorSpace /DeviceRGB /BitsPerComponent 8 >>",
            )
        )

    header_parts: list[str] = []
    body_parts: list[str] = []
    offset = 0
    for obj_num, body in objs:
        header_parts.append(f"{obj_num} {offset}")
        chunk = body + "\n"
        body_parts.append(chunk)
        offset += len(chunk.encode("latin1"))

    header_str = " ".join(header_parts) + "\n"
    first_offset = len(header_str.encode("latin1"))
    raw_objstm = (header_str + "".join(body_parts)).encode("latin1")
    compressed = zlib.compress(raw_objstm)

    pdf = (
        b"%PDF-1.5\n"
        + f"3 0 obj\n<< /Type /ObjStm /N {len(objs)} /First {first_offset} /Filter /FlateDecode /Length {len(compressed)} >>\nstream\n".encode(
            "latin1"
        )
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    return pdf


def smoke_catalog(cwd: pathlib.Path) -> None:
    print("catalog：品类清单与版本元数据")
    data = run_cli(cwd, "catalog")
    check("ok 且 18 个品类", data["ok"] and len(data["products"]) == 18)
    check("知识版本为 2026.11.21", data.get("knowledgeVersion") == "2026.11.21", str(data.get("knowledgeVersion")))
    check("费率卡版本为 2026.12.04", data.get("pricingModelVersion") == "2026.12.04", str(data.get("pricingModelVersion")))


def smoke_full_flow_and_governance(cwd: pathlib.Path) -> None:
    print("完整订单流 + 字段治理 + 多格式交接与确认")
    ingest = run_cli(cwd, "ingest", "--text", "印1000张名片，90×54mm，双面四色，下周内")
    check(
        "识别品类与字段",
        ingest["ok"] and ingest["order"]["productType"] == "名片" and ingest["order"]["quantityValue"] == 1000,
    )
    check("返回版本号 revision >= 1", ingest.get("revision", 0) >= 1)

    set_res = run_cli(cwd, "set", "--field", "paper=300g铜版纸")
    paper_val = set_res["order"].get("paper")
    card_stock = (set_res["order"].get("productSpecs") or {}).get("cardStock")
    check(
        "paper 与 cardStock 镜像同步",
        bool(paper_val) and "铜版纸" in str(paper_val) and card_stock == paper_val,
        f"paper={paper_val!r}, cardStock={card_stock!r}",
    )

    estimate = run_cli(cwd, "price")["estimate"]
    check("估价 schema 3.0", estimate["schemaVersion"] == "3.0", str(estimate.get("schemaVersion")))
    check("估价就绪", estimate["status"] == "ready", estimate["status"])
    check("区间以 ¥ 呈现", estimate["displayRange"].startswith("¥"), estimate["displayRange"])
    check("计价假设可转达", isinstance(estimate.get("assumptions"), list) and bool(estimate["assumptions"]))

    # 故意在非生产字段放入公式字符，验证 CSV 审计导出防公式注入（需在 select 之前设置）
    run_cli(cwd, "set", "--field", "purpose==SUM(A1:A2)")

    rec = run_cli(cwd, "recommend")
    check("三档校准方案", len(rec["plans"]) == 3)
    run_cli(cwd, "select", "--plan", "balanced")

    rev = run_cli(cwd, "review")
    check("review 无阻断项且可生成", rev["review"]["blockingCount"] == 0 and rev["review"]["canGenerate"] is True)

    quote = run_cli(cwd, "quote")["quote"]
    check("询价停在人工确认", quote["status"] == "awaiting_human_confirmation")

    handoff_md = run_cli(cwd, "handoff", "--out", "冒烟交接单.md")
    check(
        "MD 交接单就绪且需人工确认",
        handoff_md["status"] == "ready"
        and handoff_md["requiresHumanConfirmation"] is True
        and (cwd / "冒烟交接单.md").stat().st_size > 0,
    )

    handoff_json = run_cli(cwd, "handoff", "--format", "json", "--out", "冒烟交接单.json")
    exported_json = json.loads((cwd / "冒烟交接单.json").read_text(encoding="utf-8"))
    check(
        "JSON 交接单契约完整",
        handoff_json["format"] == "json"
        and exported_json.get("documentType") == "supplier_handoff"
        and exported_json.get("pricingModelVersion") == "2026.12.04",
    )

    run_cli(cwd, "handoff", "--format", "csv", "--out", "冒烟交接单.csv")
    csv_raw = (cwd / "冒烟交接单.csv").read_text(encoding="utf-8")
    check("CSV 含 UTF-8 BOM 与 9 列表头", csv_raw.startswith("\ufeff\"分组\",\"产品标识\""))
    check("CSV 防公式注入转义生效", "\"'=SUM(A1:A2)\"" in csv_raw)

    # 弱推断 budget 尚未确认时，confirm --order 必须被门禁拦截
    blocked_low = run_cli(cwd, "confirm", "--order", expect_ok=False)
    check("未确认弱推断时拦截 confirm --order", blocked_low["ok"] is False and "budget" in blocked_low["error"])
    run_cli(cwd, "confirm", "--field", "budget")

    conf = run_cli(cwd, "confirm", "--order", "--note", "冒烟测试人工确认")
    check("整单本地确认成功且不发送", conf["ok"] and conf["confirmation"]["status"] == "confirmed" and conf["sent"] is False)

    # 改单后确认态自动进入 stale，禁止复用旧确认
    run_cli(cwd, "set", "--field", "quantity=2000张")
    st = run_cli(cwd, "status")
    check("改单后交接单与确认态自动过期 stale", st["handoffStale"] is True and st["confirmationStatus"] == "stale")
    blocked_conf = run_cli(cwd, "confirm", "--order", expect_ok=False)
    check("过期状态下禁止再次 confirm --order", blocked_conf["ok"] is False)

    check("reset 删除订单", run_cli(cwd, "reset")["ok"])


def smoke_schema3_categories(cwd: pathlib.Path) -> None:
    print("Schema 3.0 新增条件计价品类：纸杯 / 联单 / PVC 展板")
    run_cli(cwd, "ingest", "--file", "cup.json", "--text", "做1000个纸杯，350ml，280g淋膜纸，单面四色，下周内")
    cup_est = run_cli(cwd, "price", "--file", "cup.json")["estimate"]
    check("纸杯 Schema 3.0 ready", cup_est["schemaVersion"] == "3.0" and cup_est["status"] == "ready", cup_est["status"])

    run_cli(cwd, "ingest", "--file", "form.json", "--text", "做50本三联单，A5，50g无碳纸，单面黑白，下周内")
    form_est = run_cli(cwd, "price", "--file", "form.json")["estimate"]
    check("联单 Schema 3.0 ready", form_est["schemaVersion"] == "3.0" and form_est["status"] == "ready", form_est["status"])

    run_cli(cwd, "ingest", "--file", "pvc.json", "--text", "做20块PVC展板，600×800mm，5mm厚PVC板，单面四色，墙面张贴，一周内")
    run_cli(cwd, "set-spec", "--file", "pvc.json", "--field", "boardThickness=5mm", "--field", "displayMaterial=PVC板")
    pvc_est = run_cli(cwd, "price", "--file", "pvc.json")["estimate"]
    check("PVC 展板 Schema 3.0 ready", pvc_est["schemaVersion"] == "3.0" and pvc_est["status"] == "ready", pvc_est["status"])


def smoke_simulate_readonly(cwd: pathlib.Path) -> None:
    print("simulate：只读量价拐点 + What-If 试算（零副作用）")
    order_file = cwd / "sim-flyer.json"
    run_cli(cwd, "ingest", "--file", "sim-flyer.json", "--text", "印200张A4单页，157g铜版纸，双面四色，一周内")
    before_bytes = order_file.read_bytes()

    sim1 = run_cli(cwd, "simulate", "--file", "sim-flyer.json")
    s1 = sim1["simulation"]
    check("simulate 返回只读标记与阶梯档位", sim1["readOnly"] is True and len(s1["tiers"]) >= 5)
    check(
        "自动识别 500 张性价比拐点",
        isinstance(s1.get("sweetSpot"), dict) and s1["sweetSpot"]["quantity"] == 500,
        str(s1.get("sweetSpot")),
    )

    sim2 = run_cli(
        cwd,
        "simulate",
        "--file",
        "sim-flyer.json",
        "--paper",
        "200g哑粉纸",
        "--finishing",
        "哑膜",
        "--quantities",
        "100,500,1000",
    )
    s2 = sim2["simulation"]
    check(
        "What-If 差额可比且上涨",
        s2["delta"]["comparable"] is True and s2["delta"]["direction"] == "up" and len(s2["tiers"]) == 3,
    )
    check("simulate 严格只读：订单文件逐字节未变", order_file.read_bytes() == before_bytes)


def smoke_negation_and_tombstones(cwd: pathlib.Path) -> None:
    print("字段治理：自然语言否定 + clear / reject / confirm + 墓碑防重填")
    run_cli(cwd, "ingest", "--file", "neg.json", "--text", "做500张名片，90×54mm，300g铜版纸，双面四色，哑膜，下周内")
    neg = run_cli(cwd, "ingest", "--file", "neg.json", "--text", "不要300g铜版纸，也不要覆膜")
    check(
        "自然语言否定清除纸张/镜像并取消覆膜",
        "paper" not in neg["order"]
        and "cardStock" not in (neg["order"].get("productSpecs") or {})
        and neg["order"].get("finishing") == "无特殊工艺"
        and "paper" in neg["negated"]
        and "productSpecs.cardStock" in neg["negated"],
        json.dumps({"order": neg["order"], "negated": neg["negated"]}, ensure_ascii=False),
    )
    check(
        "墓碑记录 negated 动作",
        any(t["field"] == "paper" and t["action"] == "negated" for t in neg["tombstones"]),
    )

    run_cli(cwd, "ingest", "--file", "gov.json", "--text", "印500份A4宣传册，32页骑马钉，157g哑粉纸，双面四色，下周内")
    rej = run_cli(cwd, "reject", "--file", "gov.json", "--field", "purpose")
    check("reject 清除弱推断并登记墓碑", "purpose" not in rej["order"] and "purpose" not in rej["lowConfidence"])
    check("墓碑含 purpose(reject)", any(t["field"] == "purpose" and t["action"] == "reject" for t in rej["tombstones"]))

    # 后续弱推断对话不重填已被 reject 的字段
    re_ing = run_cli(cwd, "ingest", "--file", "gov.json", "--text", "帮我做宣传册，数量改成600")
    check("墓碑阻止弱推断重填 purpose", "purpose" not in re_ing["order"])

    conf_f = run_cli(cwd, "confirm", "--file", "gov.json", "--field", "budget")
    check("confirm --field 升级确认态", "budget" in conf_f["confirmed"] and "budget" not in conf_f["lowConfidence"])

    clr = run_cli(cwd, "clear", "--file", "gov.json", "--field", "binding")
    check("clear 清空字段并记墓碑", "binding" not in clr["order"] and any(t["field"] == "binding" and t["action"] == "clear" for t in clr["tombstones"]))


def smoke_industry_risks(cwd: pathlib.Path) -> None:
    print("行业风险规则：书脊厚度 / 折页爆裂 / 专色陷印")
    r_book = run_cli(cwd, "ingest", "--file", "thick.json", "--text", "印500份A4画册，64页骑马钉，157g铜版纸，双面四色，下周内")
    codes = {r.get("code") for r in r_book["validation"]["risks"]}
    check("64P 骑马钉触发厚页书脊预警", "booklet_saddle_thickness" in codes, str(codes))

    r_fold = run_cli(cwd, "ingest", "--file", "fold.json", "--text", "印500份三折页，展开297×210mm，250g铜版纸，双面四色，下周内")
    fold_codes = {r.get("code") for r in r_fold["validation"]["risks"]}
    check("250g 三折页触发压痕爆裂风险", "folding_creasing_cracking" in fold_codes, str(fold_codes))


def smoke_deep_preflight(cwd: pathlib.Path) -> None:
    print("深度 PDF 预检：FlateDecode /ObjStm 解压 + 跨字段硬校验")
    run_cli(cwd, "ingest", "--file", "pf.json", "--text", "印500份A4宣传册，16页骑马钉，157g哑粉纸，双面四色，下周内")
    pdf_path = cwd / "compressed_3p.pdf"
    pdf_path.write_bytes(_build_synthetic_objstm_pdf(page_count=3, gutter_three_side_bleed=False, include_low_res_image=True))

    pf = run_cli(cwd, "preflight", str(pdf_path), "--file", "pf.json")
    clues = pf["clues"]
    res = pf["result"]
    check("成功本地解压 ObjStm 压缩对象流", clues["compressedStreams"]["decoded"] >= 1 and clues["compressedStreams"]["objStmCount"] >= 1)
    check("从压缩流解析出真实页数 3 页", res["pageCount"] == 3, str(res.get("pageCount")))
    check("跨字段检出订单页数不一致（3 vs 16）", res["expectedPagesMatch"] is False)
    check("检出画册奇数页预警", any("奇数" in w for w in res["warnings"]))
    check("实测四边出血约 3.0mm", res["measuredBleedMm"] is not None and res["measuredBleedMm"] >= 2.8, str(res.get("measuredBleedMm")))
    check("检出 RGB 与低清图线索", any("RGB" in w for w in res["warnings"]) and any("低分辨率" in w for w in res["warnings"]))
    check("预检结果已回写订单状态", pf["savedToOrder"] is True)

    rev = run_cli(cwd, "review", "--file", "pf.json")
    check("handoff 文档可继承预检检查表", bool(run_cli(cwd, "handoff", "--file", "pf.json")["document"]["items"][0]["file"]["checks"]))
    check("review 正常读取预检状态", rev["ok"] is True)

    # 画册三边外切口 3mm + 订口边 0mm 豁免测试
    gutter_pdf = cwd / "gutter_4p.pdf"
    gutter_pdf.write_bytes(_build_synthetic_objstm_pdf(page_count=4, gutter_three_side_bleed=True, include_low_res_image=False))
    pf_g = run_cli(cwd, "preflight", str(gutter_pdf), "--file", "pf.json", "--no-save")
    bleed_check = next((c for c in pf_g["result"]["checks"] if c.get("label") == "实测单边出血"), {})
    check("画册三边外切口出血豁免通过", bleed_check.get("status") == "ok" and "三边出血" in str(bleed_check.get("detail")), str(bleed_check))


def smoke_multi_product(cwd: pathlib.Path) -> None:
    print("多产品拆单：名片 + 纸杯")
    detect = run_cli(cwd, "ingest", "--text", "做500张名片和200个纸杯")
    check("检测为多产品", detect.get("multiProduct") is True and bool(detect.get("hint")))
    card = run_cli(cwd, "ingest", "--file", "名片.json", "--text", "做500张名片和200个纸杯", "--pick-item", "0")
    cup = run_cli(cwd, "ingest", "--file", "纸杯.json", "--text", "做500张名片和200个纸杯", "--pick-item", "1")
    check("拆单0=名片500张", card["order"]["productType"] == "名片" and card["order"]["quantityValue"] == 500)
    check("拆单1=纸杯200个", cup["order"]["productType"] == "纸杯" and cup["order"]["quantityValue"] == 200)


def smoke_terms_v1_and_path_guard(cwd: pathlib.Path) -> None:
    print("术语解释 + v1 状态向后兼容 + 路径边界守卫")
    data = run_cli(cwd, "terms", "哑粉纸和铜版纸有什么区别")
    check("解释可用且带知识版本 2026.11.21", data["ok"] and bool(data.get("answer")) and data.get("knowledgeVersion") == "2026.11.21")

    # 模拟旧版 v1.3.0 状态文件读取兼容
    v1_file = cwd / "legacy_v1.json"
    v1_file.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "knowledgeVersion": "2026.09.05",
                "order": {"productType": "名片", "quantity": "500 张", "quantityValue": 500, "quantityUnit": "张"},
                "meta": {"lowConfidence": {}, "selectedPlan": None, "fieldMeta": {}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    st_v1 = run_cli(cwd, "status", "--file", "legacy_v1.json")
    check("旧版 v1 状态文件无缝兼容", st_v1["ok"] and st_v1["order"]["productType"] == "名片" and st_v1["revision"] == 0)

    bad_traversal = run_cli(cwd, "ingest", "--file", "../escape.json", "--text", "印500张名片", expect_ok=False)
    check("拒绝 .. 路径穿越", bad_traversal["ok"] is False and ".." in bad_traversal["error"])

    outside_path = str(cwd.parent / "outside-write.json")
    bad_outside = run_cli(cwd, "ingest", "--file", outside_path, "--text", "印500张名片", expect_ok=False)
    check("拒绝向当前工作目录外写入", bad_outside["ok"] is False)


def main() -> int:
    if not CLI.exists():
        print(f"error: 找不到 {CLI}", file=sys.stderr)
        return 1
    cwd = pathlib.Path(tempfile.mkdtemp(prefix="printops-smoke-"))
    try:
        smoke_catalog(cwd)
        smoke_full_flow_and_governance(cwd)
        smoke_schema3_categories(cwd)
        smoke_simulate_readonly(cwd)
        smoke_negation_and_tombstones(cwd)
        smoke_industry_risks(cwd)
        smoke_deep_preflight(cwd)
        smoke_multi_product(cwd)
        smoke_terms_v1_and_path_guard(cwd)
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} 项失败：{', '.join(failures)}", file=sys.stderr)
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
