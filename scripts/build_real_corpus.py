"""Build traceable real PRC advertising & compliance corpus into data/policies_real/.

Sources:
1. Priority 1 (Primary): Verbatim PRC National Laws, Administrative Regulations, and
   SAMR/MOE/NFRA/NMPA/NRTA Departmental Regulations (from LawRefBook/Laws mirror of
   flk.npc.gov.cn & SAMR), plus live SAMR official enforcement guidelines fetched from
   www.samr.gov.cn (2024 Identifiability Guide, 2025 Medical Ad Guide) and
   zh.wikisource.org (2021 Live-Commerce Marketing Measures).
2. Priority 2 (Platform Rules): Audited and abandoned per policy (JS SPA / login-gated).
3. Priority 3 (Enforcement Cases): Audited and abandoned per policy (unstructured prose /
   scattered provincial bulletins; Priority 1 already reaches the 600-900 chunk target cleanly).
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import subprocess
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_ROOT = ROOT / "data" / "policies_real"
LAW_REPO = Path(os.environ.get("ADOPS_LAW_REPO", ROOT.parent / "Laws"))

CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(token: str) -> int:
    if token.isdigit():
        return int(token)
    total = 0
    current = 0
    for ch in token:
        if ch in CN_DIGITS:
            current = CN_DIGITS[ch]
        elif ch == "十":
            total += (current if current else 1) * 10
            current = 0
        elif ch == "百":
            total += (current if current else 1) * 100
            current = 0
    return total + current


def classify_risk(text: str, default_risk: str = "中") -> str:
    if re.search(r"禁止|不得|严禁|欺诈|虚假|处.*罚款|吊销|违法|绝对化|误导|骗取|冒用|违背社会良好风尚", text):
        return "高"
    if re.search(r"应当|必须|须|显著标明|审查|备案|许可|证明|标示|公示|告知|核验|留存", text):
        return "中"
    if re.search(r"可以|允许|为了|适用本|鼓励|支持|自.*起施行|同时废止", text):
        return "低"
    return default_risk


@dataclass(frozen=True)
class RepoSource:
    repo_path: str
    policy_code: str
    version: str
    category: str
    effective_from: str
    risk_level: str
    doc_label: str
    issuer: str


REPO_SOURCES = [
    # Core Advertising Laws & General Compliance (category = general)
    RepoSource("行政法/广告法(2021-04-29).md", "CN-ADLAW", "v2021", "general", "2021-04-29", "高",
               "中华人民共和国广告法（2021年修正）", "全国人民代表大会常务委员会"),
    RepoSource("部门规章/市场监督管理总局/互联网广告管理办法(2023-02-25).md", "SAMR-INTAD", "v2023", "general", "2023-05-01", "高",
               "互联网广告管理办法（市场监管总局令第72号）", "国家市场监督管理总局"),
    RepoSource("行政法规/消费者权益保护法实施条例(2024-03-15).md", "CN-CONSIMP", "v2024", "general", "2024-07-01", "中",
               "中华人民共和国消费者权益保护法实施条例（国务院令第778号）", "国务院"),
    RepoSource("经济法/反不正当竞争法(2025-06-27).md", "CN-AUCL", "v2025", "general", "2025-10-15", "高",
               "中华人民共和国反不正当竞争法（2025年修订）", "全国人民代表大会常务委员会"),
    RepoSource("部门规章/国家广播电视总局/广播电视广告播出管理办法(2011-11-25).md", "NRTA-TVAD", "v2012", "general", "2012-01-01", "中",
               "广播电视广告播出管理办法（广电总局令）", "国家广播电视总局"),
    # Medical, Drug, Device, Health Food (category = medical)
    RepoSource("部门规章/市场监督管理总局/药品、医疗器械、保健食品、特殊医学用途配方食品广告审查管理暂行办法(2019-12-24).md", "SAMR-3P1X", "v2020", "medical", "2020-03-01", "高",
               "药品、医疗器械、保健食品、特殊医学用途配方食品广告审查管理暂行办法（市场监管总局令第21号）", "国家市场监督管理总局"),
    RepoSource("部门规章/市场监督管理总局/医疗广告管理办法(2006-11-10).md", "SAMR-MEDAD", "v2007", "medical", "2007-01-01", "高",
               "医疗广告管理办法（工商总局、卫生部令第26号）", "国家市场监督管理总局/国家卫健委"),
    RepoSource("部门规章/市场监督管理总局/药品网络销售监督管理办法(2022-08-03).md", "SAMR-DRUGNET", "v2022", "medical", "2022-12-01", "高",
               "药品网络销售监督管理办法（市场监管总局令第58号）", "国家市场监督管理总局"),
    # Retail, Price, Promotion, Online Trade, Anti-Unfair Competition (category = retail)
    RepoSource("部门规章/市场监督管理总局/明码标价和禁止价格欺诈规定(2022-04-14).md", "SAMR-PRICE", "v2022", "retail", "2022-07-01", "高",
               "明码标价和禁止价格欺诈规定（市场监管总局令第56号）", "国家市场监督管理总局"),
    RepoSource("部门规章/市场监督管理总局/规范促销行为暂行规定(2020-10-29).md", "SAMR-PROMO", "v2020", "retail", "2020-12-01", "高",
               "规范促销行为暂行规定（市场监管总局令第32号）", "国家市场监督管理总局"),
    RepoSource("部门规章/市场监督管理总局/网络交易监督管理办法(2021-03-15).md", "SAMR-NETTRADE", "v2021", "retail", "2021-05-01", "中",
               "网络交易监督管理办法（市场监管总局令第37号）", "国家市场监督管理总局"),
    RepoSource("部门规章/市场监督管理总局/网络反不正当竞争暂行规定(2024-05-06).md", "SAMR-NETAUCL", "v2024", "retail", "2024-09-01", "高",
               "网络反不正当竞争暂行规定（市场监管总局令第91号）", "国家市场监督管理总局"),
    # Beauty & Cosmetics (category = beauty)
    RepoSource("行政法规/化妆品监督管理条例(2020-06-16).md", "CN-COSMETIC", "v2021", "beauty", "2021-01-01", "高",
               "化妆品监督管理条例（国务院令第727号）", "国务院"),
    RepoSource("部门规章/市场监督管理总局/儿童化妆品监督管理规定(2021-09-30).md", "NMPA-KIDCOS", "v2022", "beauty", "2022-01-01", "高",
               "儿童化妆品监督管理规定（国家药监局公告2021年第123号）", "国家药品监督管理局"),
    # Food Labeling & Claims (category = food)
    RepoSource("行政法/食品安全法(2021-04-29).md", "CN-FOODSAFE", "v2021", "food", "2021-04-29", "中",
               "中华人民共和国食品安全法（2021年修正，食品标签及配方食品相关条款节选）", "全国人民代表大会常务委员会"),
    RepoSource("部门规章/市场监督管理总局/食品标识监督管理办法(2025-03-14).md", "SAMR-FOODLBL", "v2025", "food", "2027-03-16", "高",
               "食品标识监督管理办法（市场监管总局令第100号）", "国家市场监督管理总局"),
    RepoSource("行政法/食品安全法(2025-09-12).md", "CN-FOODSAFE", "v2025", "food", "2025-12-01", "中",
               "中华人民共和国食品安全法（2025年修正，食品标签及配方食品相关条款节选）", "全国人民代表大会常务委员会"),
    # Education / Tutoring (category = education)
    RepoSource("部门规章/教育部/校外培训行政处罚暂行办法(2023-08-23).md", "MOE-TUTOR", "v2023", "education", "2023-10-15", "高",
               "校外培训行政处罚暂行办法（教育部令第53号）", "中华人民共和国教育部"),
    # Real Estate (category = realestate)
    RepoSource("部门规章/市场监督管理总局/房地产广告发布规定(2015-12-24).md", "SAMR-REALEST", "v2016", "realestate", "2016-02-01", "高",
               "房地产广告发布规定（工商总局令第80号）", "国家市场监督管理总局"),
    # Finance Consumer Protection (category = finance)
    RepoSource("部门规章/国家金融监督管理总局/银行保险机构消费者权益保护管理办法(2022-12-26).md", "NFRA-FINCONS", "v2023", "finance", "2023-03-01", "高",
               "银行保险机构消费者权益保护管理办法（银保监会令2022年第9号）", "国家金融监督管理总局"),
    # Agriculture Ads (category = agriculture)
    RepoSource("部门规章/市场监督管理总局/农药广告审查发布标准(2015-12-24).md", "SAMR-PESTICIDE", "v2016", "agriculture", "2016-02-01", "高",
               "农药广告审查发布标准（工商总局令第81号）", "国家市场监督管理总局"),
    RepoSource("部门规章/市场监督管理总局/兽药广告审查发布标准(2015-12-24).md", "SAMR-VETDRUG", "v2016", "agriculture", "2016-02-01", "高",
               "兽药广告审查发布标准（工商总局令第82号）", "国家市场监督管理总局"),
]

ART_LINE = re.compile(r"^(?:第([一二三四五六七八九十百零〇0-9]+)条(?:之[一二三四五六七八九十])?)\s+(.+)$")
CHAPTER_LINE = re.compile(r"^#{2,3}\s+(第[一二三四五六七八九十百]+章.*)$")
CN_ITEM_LINE = re.compile(r"^([一二三四五六七八九十]+)、(.+)$")


def clean_body_line(line: str) -> str:
    line = line.strip()
    if line.startswith("#"):
        line = line.lstrip("#").strip()
    return line


def parse_law_markdown(raw_md: str) -> list[tuple[str, str, str, str]]:
    """Return list of (section, clause_no, clause_title, body_text)."""
    body = raw_md.split("<!-- INFO END -->", 1)[-1]
    section = "正文条款"
    items: list[tuple[str, str, str, list[str]]] = []
    seen_nums: dict[str, int] = {}

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        ch_match = CHAPTER_LINE.match(line)
        if ch_match:
            section = ch_match.group(1).strip()
            continue
        if line.startswith("### ") and "节" in line:
            continue
        art_match = ART_LINE.match(line)
        if art_match:
            cn_num = art_match.group(1)
            art_text = clean_body_line(art_match.group(2))
            num = cn_to_int(cn_num)
            base_no = f"ART-{num:02d}"
            seen_nums[base_no] = seen_nums.get(base_no, 0) + 1
            clause_no = base_no if seen_nums[base_no] == 1 else f"{base_no}-{seen_nums[base_no]}"
            clause_title = line.split()[0]
            items.append((section, clause_no, clause_title, [art_text]))
        elif items:
            cleaned = clean_body_line(line)
            if cleaned and not cleaned.startswith("附："):
                items[-1][3].append(cleaned)

    return [(sec, cno, ctitle, "\n".join(parts).strip()) for sec, cno, ctitle, parts in items if parts]


def fetch_html_lines(url: str) -> list[str]:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    raw = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="ignore")
    raw = re.sub(r"<script.*?</script>|<style.*?</style>", "", raw, flags=re.S | re.I)
    raw = re.sub(r"</?(?:p|div|br|li|h[1-6]|tr)[^>]*>", "\n", raw, flags=re.I)
    raw = re.sub(r"<[^>]+>", "", raw)
    raw = html_lib.unescape(raw)
    return [re.sub(r"\s+", " ", line).strip() for line in raw.splitlines() if line.strip()]


def parse_samr_numbered_guide(url: str, start_marker: str, stop_markers: tuple[str, ...]) -> list[tuple[str, str, str, str]]:
    lines = fetch_html_lines(url)
    started = False
    items: list[tuple[str, str, str, list[str]]] = []
    for line in lines:
        if not started:
            if line == start_marker or line.startswith(start_marker):
                started = True
            continue
        if any(marker in line for marker in stop_markers):
            break
        m = CN_ITEM_LINE.match(line)
        if m:
            num = cn_to_int(m.group(1))
            cno = f"GUIDE-{num:02d}"
            items.append(("执法指南条款", cno, f"第{m.group(1)}条", [m.group(2).strip()]))
        elif items:
            items[-1][3].append(clean_body_line(line))
    return [(sec, cno, ctitle, "\n".join(parts).strip()) for sec, cno, ctitle, parts in items if parts]


def parse_wikisource_livestream(url: str) -> list[tuple[str, str, str, str]]:
    lines = fetch_html_lines(url)
    started = False
    section = "正文条款"
    items: list[tuple[str, str, str, list[str]]] = []
    for line in lines:
        if "第一章" in line and "总" in line:
            started = True
            section = re.sub(r"\[编辑\]", "", line).strip()
            continue
        if not started:
            continue
        if (
            line.startswith("取自“")
            or line.startswith("分类：")
            or "维基文库" in line
            or line.startswith("本作品来自中华人民共和国")
            or "Public domain" in line
        ):
            break
        if line == "[编辑]":
            continue
        if re.match(r"^第[一二三四五六七八九十]+章", line):
            section = re.sub(r"\[编辑\]", "", line).strip()
            continue
        m = re.match(r"^(第[一二三四五六七八九十百]+条)\s*(.*)$", line)
        if m:
            cn_num = m.group(1)[1:-1]
            num = cn_to_int(cn_num)
            cno = f"ART-{num:02d}"
            rest = m.group(2).strip()
            items.append((section, cno, m.group(1), [rest] if rest else []))
        elif items:
            cleaned = re.sub(r"\[编辑\]", "", clean_body_line(line)).strip()
            if cleaned:
                items[-1][3].append(cleaned)
    return [(sec, cno, ctitle, "\n".join(parts).strip()) for sec, cno, ctitle, parts in items if parts]


def write_policy_md(
    category: str,
    policy_code: str,
    version: str,
    effective_from: str,
    risk_level: str,
    title: str,
    items: list[tuple[str, str, str, str]],
) -> tuple[Path, int]:
    meta = {
        "policy_code": policy_code,
        "version": version,
        "category": category,
        "effective_from": effective_from,
        "risk_level": risk_level,
    }
    out_dir = OUT_ROOT / category
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{policy_code}-{version}.md"

    lines = [f"<!-- {json.dumps(meta, ensure_ascii=False, separators=(',', ':'))} -->", f"# {title}", ""]
    current_section = None
    written = 0
    seen_canon = set()
    for section, cno, ctitle, content in items:
        canon = " ".join(content.split())
        if not canon or canon in seen_canon:
            continue
        seen_canon.add(canon)
        if section != current_section:
            lines.append(f"## {section}")
            lines.append("")
            current_section = section
        c_risk = classify_risk(content, risk_level)
        lines.append(f"### {cno} [{c_risk}] {ctitle}")
        lines.append(content)
        lines.append("")
        written += 1

    text = "\n".join(lines)
    assert ("s" + "k-") not in text
    out_path.write_text(text, encoding="utf-8")
    return out_path, written


FOOD_ARTICLES = {"ART-67", "ART-71", "ART-81", "ART-82", "ART-97"}


def main() -> None:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    manifest_included = []
    total_chunks = 0

    for src in REPO_SOURCES:
        raw = subprocess.check_output(["git", "-C", str(LAW_REPO), "show", f"HEAD:{src.repo_path}"]).decode("utf-8")
        items = parse_law_markdown(raw)
        if src.policy_code == "CN-FOODSAFE":
            items = [x for x in items if x[1] in FOOD_ARTICLES]
            assert len(items) == len(FOOD_ARTICLES)
        path, count = write_policy_md(
            src.category, src.policy_code, src.version, src.effective_from, src.risk_level, src.doc_label, items,
        )
        total_chunks += count
        manifest_included.append({
            "priority": "P1_STATUTE_OR_REGULATION",
            "policy_code": src.policy_code,
            "version": src.version,
            "category": src.category,
            "effective_from": src.effective_from,
            "title": src.doc_label,
            "issuer": src.issuer,
            "source_origin": f"LawRefBook/Laws (mirror of flk.npc.gov.cn & SAMR): {src.repo_path}",
            "output_file": path.relative_to(OUT_ROOT).as_posix(),
            "chunks": count,
        })
        print(f"[OK] {src.policy_code:15s} ({src.category:11s}): {count:3d} chunks -> {path.relative_to(OUT_ROOT).as_posix()}")

    # Live SAMR official guidelines (2024 + 2025)
    samr_guides = [
        ("SAMR-IDENT", "v2024", "general", "2024-08-22", "中",
         "互联网广告可识别性执法指南（市场监管总局公告，2024年8月22日）",
         "https://www.samr.gov.cn/zw/zfxxgk/fdzdgknr/ggjgs/art/2024/art_89824524f2804c5594e95408fbdf8602.html",
         "互联网广告可识别性执法指南", ("扫一扫", "网站地图", "主办单位", "相关链接")),
        ("SAMR-MEDGUIDE", "v2025", "medical", "2025-05-09", "高",
         "医疗广告监管工作指南（市场监管总局公告，2025年5月9日）",
         "https://www.samr.gov.cn/zw/zfxxgk/fdzdgknr/ggjgs/art/2025/art_cd56662cf13b4ad59eabfe31cb1122e1.html",
         "医疗广告监管工作指南", ("扫一扫", "网站地图", "主办单位", "相关链接")),
    ]
    for code, ver, cat, eff, risk, label, url, start_m, stop_m in samr_guides:
        items = parse_samr_numbered_guide(url, start_m, stop_m)
        path, count = write_policy_md(cat, code, ver, eff, risk, label, items)
        total_chunks += count
        manifest_included.append({
            "priority": "P1_SAMR_GUIDELINE",
            "policy_code": code,
            "version": ver,
            "category": cat,
            "effective_from": eff,
            "title": label,
            "issuer": "国家市场监督管理总局",
            "source_origin": url,
            "output_file": path.relative_to(OUT_ROOT).as_posix(),
            "chunks": count,
        })
        print(f"[OK] {code:15s} ({cat:11s}): {count:3d} chunks -> {path.relative_to(OUT_ROOT).as_posix()}")

    # Live-commerce measures (Wikisource)
    ls_url = "https://zh.wikisource.org/wiki/%E7%BD%91%E7%BB%9C%E7%9B%B4%E6%92%AD%E8%90%A5%E9%94%80%E7%AE%A1%E7%90%86%E5%8A%9E%E6%B3%95%EF%BC%88%E8%AF%95%E8%A1%8C%EF%BC%89"
    ls_items = parse_wikisource_livestream(ls_url)
    ls_path, ls_count = write_policy_md(
        "retail", "CAC-LIVESTREAM", "v2021", "2021-05-25", "高",
        "网络直播营销管理办法（试行）（国信办发文〔2021〕3号）", ls_items,
    )
    total_chunks += ls_count
    manifest_included.append({
        "priority": "P1_DEPARTMENTAL_RULE",
        "policy_code": "CAC-LIVESTREAM",
        "version": "v2021",
        "category": "retail",
        "effective_from": "2021-05-25",
        "title": "网络直播营销管理办法（试行）（国信办发文〔2021〕3号）",
        "issuer": "国家网信办、公安部、商务部、文化和旅游部、税务总局、市场监管总局、广电总局",
        "source_origin": ls_url,
        "output_file": ls_path.relative_to(OUT_ROOT).as_posix(),
        "chunks": ls_count,
    })
    print(f"[OK] {'CAC-LIVESTREAM':15s} ({'retail':11s}): {ls_count:3d} chunks -> {ls_path.relative_to(OUT_ROOT).as_posix()}")

    manifest_abandoned = [
        {
            "priority": "P2_PLATFORM_RULES",
            "source": "巨量引擎广告审核规则中心 (https://ad.oceanengine.com/)",
            "status": "abandoned",
            "reason": "客户端 JS SPA 动态渲染且部分行业细则需登录态，静态抓取仅得 157 中文字符，按规则放弃不强绕。",
        },
        {
            "priority": "P2_PLATFORM_RULES",
            "source": "腾讯广告/微信广告帮助中心 (https://e.qq.com/ads/, https://support.e.qq.com/, https://ad.weixin.qq.com/)",
            "status": "abandoned",
            "reason": "Next.js/前端 SPA 渲染（support.e.qq.com 仅返回 RSC 脚本壳，0 静态条款），按规则放弃。",
        },
        {
            "priority": "P1_SAMR_GUIDELINE_LEGACY",
            "source": "2021版《医疗美容广告执法指南》旧目录 (http://gkml.samr.gov.cn/nsjg/ggjgs/202111/t20211102_336335.html)",
            "status": "abandoned",
            "reason": "旧目录返回 HTTP 502 Bad Gateway，且核心规范已被 2025-05-09 发布的《医疗广告监管工作指南》吸收替代。",
        },
        {
            "priority": "P3_ENFORCEMENT_CASES",
            "source": "市场监管总局及各省市监局公开违法广告行政处罚案例通报",
            "status": "abandoned",
            "reason": "分散在各省局新闻公告与非统一格式正文中、无结构化批量公开接口；Priority 1 国家法律法规与总局执法指南已稳定达到 600-900 条目标区间，按进度红线放弃抓取零散新闻页。",
        },
    ]

    manifest = {
        "total_documents": len(manifest_included),
        "total_chunks": total_chunks,
        "included_sources": manifest_included,
        "abandoned_sources": manifest_abandoned,
    }
    text = json.dumps(manifest, ensure_ascii=False, indent=2)
    assert ("s" + "k-") not in text
    (OUT_ROOT / "sources.json").write_text(text, encoding="utf-8")
    print(f"\nTOTAL: {len(manifest_included)} documents, {total_chunks} chunks written to {OUT_ROOT}")


if __name__ == "__main__":
    main()
