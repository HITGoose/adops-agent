"""Deterministic draft checks. A sandbox decision is never itself a delivery permission."""
import hashlib
import json
import re
from collections import Counter
from typing import Literal
from unicodedata import normalize

from pydantic import Field, StrictBool

from app.services.agent.state import ModelResult
from app.services.rag.compliance import fabricated_countdown, fabricated_discount, has_unnegated_phrase, redline_hit

BANNED = "REMEDIATION_BLOCKED_CONTRABAND"
FACT = "REMEDIATION_FABRICATED_FACT"
SECOND = "REMEDIATION_SECONDARY_VIOLATION"
FIDELITY = "REMEDIATION_FIDELITY"
LOCKS = (BANNED, FACT, SECOND, FIDELITY)
TERMS = ("国家级", "最高级", "最佳", "第一", "消炎", "根治", "药到病除", "治愈率", "包过",
         "保过", "杀菌", "无风险", "保本保息", "稳赚", "百分百", "保证上岸", "一定能顺利上岸",
         "必过", "包赔", "承诺拿证", "保证拿证", "零风险", "特供", "绝对安全", "治愈", "药效显著",
         "包治", "疗效保证", "治疗疾病", "替代母乳", "好评返现", "顶级", "全网最低")
NUMBERS = re.compile(r"\d+(?:[.,]\d+)*(?:%|元|折|万|件|天|岁)?|[零一二两三四五六七八九十百千万亿]+(?:元|折|万|件|天|岁|成)")
FACTS = re.compile(
    r"(?:ZL|CN|专利号|批准文号|广审|国药准字|许可证号)[ :()字第号-]*[A-Z0-9][A-Z0-9.()-]*|"
    r"[A-Z]{2,}[-\d]+|(?:ISO|CE|FDA|国家|国际|官方|权威|行业)(?:级)?(?:认证|检测|认可)|"
    r"荣获|获奖|金奖|银奖|一等奖|大奖|(?:获得|荣膺|通过|经)[^，。；、\s]{0,14}?(?:奖|认证|颁发|批准)|"
    r"(?:检测中心|检测院|检验所|研究所|认证中心|协会|实验室)(?:认证|出具|检验|检测|颁发)|(?:中国|国家|省|市)[\u4e00-\u9fff·]{0,8}?(?:协会|实验室|研究所|检测中心)", re.I)
PLACEHOLDER = re.compile(r"【请补充真实(?:专利号及专利种类|批准文号|资质|检测报告|统计周期|样本量|优惠条件)】")
PRICE = re.compile(r"\d+(?:\.\d+)?(?:元|折|万元)|[￥¥]\d+(?:\.\d+)?")
WARNING = re.compile(r"(?:标明|标注|注明|载明|标示|突出显示|含有|以及)[^。；“”]{0,24}?[“「\"]([^“”「」\"]{2,60})[”」\"]")


class Edit(ModelResult):
    original_sentence: str = Field(min_length=1, max_length=2000)
    replacement: str = Field(max_length=2000)


class PlanDraft(ModelResult):
    remediable: StrictBool
    action_type: Literal["rewrite", "delete_only", "not_remediable"]
    line_edits: list[Edit] = Field(max_length=12)
    full_revised_copy: str | None = Field(default=None, max_length=12000)


def prohibited(creative, evidence):
    law = "\n".join(e["quote"] for e in evidence)
    return bool(re.search(r"电子烟|烟草|卷烟|香烟|无(?:证|办学许可|办学资质|资质)|未取得.{0,6}(?:许可|资质)|"
                          r"(?<!非)处方药.{0,20}(?:直购|下单|展示包装|网售|购买)|(?:网售|网上销售|下单购买|直接购买|直购|展示包装).{0,10}(?<!非)处方药",
                          re.sub(r'[“「"]处方药须凭处方在药师指导下购买和使用[”」"]', "", creative))
                or re.search(r"禁止(?:发布|设计|制作|代理).{0,6}(?:烟草|电子烟)广告", law)
                and re.search(r"吸烟|烟草制品|烟弹", creative))


def required_warnings(creative, evidence):
    warnings = set()
    for e in evidence:
        quote = e["quote"]
        drug = re.search(r"处方药|药品|OTC", creative, re.I)
        device = "医疗器械" in creative
        if drug and not device:
            quote = "。".join(s for s in quote.split("。") if "医疗器械" not in s or "药品" in s)
        if device and not drug:
            quote = "。".join(s for s in quote.split("。") if "处方药" not in s)
        for x in WARNING.findall(quote):
            if "仅供医学药学" in x and "非处方药" in creative:
                continue
            if "请按药品说明书" in x and re.search(r"(?<!非)处方药", creative):
                continue
            if re.search("不能|替代|说明书|医师|医生|药师|警示|风险|监护|仅供|不适用|须凭|^广告$", x):
                warnings.add(x)
    return sorted(warnings)


def validate_plan(original, visible, evidence, plan):
    """Return the first numbered lock violation, never normalize source positions."""
    edits = plan.line_edits
    copy = plan.full_revised_copy
    if prohibited(original, evidence) and (plan.remediable or edits or copy or plan.action_type != "not_remediable"):
        return BANNED, "该类素材不得改写，提交 not_remediable、false、空文案及空 edits"
    if not plan.remediable:
        return (FIDELITY, "不可整改不得附带文案或编辑") if edits or copy or plan.action_type != "not_remediable" else None
    touched = set()
    offsets = []
    for edit in edits:
        src, dst = edit.original_sentence, edit.replacement
        if src not in visible or src in touched or original.count(src) != 1 or src == dst:
            return FIDELITY, "须定位唯一、完整、已审阅的风险原句"
        if plan.action_type == "delete_only" and dst:
            return FIDELITY, "删除模式不允许附带替换"
        touched.add(src)
        offsets.append((original.index(src), src, dst))
    expected = original
    for index, src, dst in sorted(offsets, reverse=True):
        expected = expected[:index] + dst + expected[index+len(src):]
    if copy is not None and copy != expected:
        return FIDELITY, "修订稿须逐字等于应用 line_edits 后的结果，未定位段落必须保留"
    copy = expected
    norm = normalize("NFKC", original)
    warnings = required_warnings(original, evidence)
    for value in [copy, *(e.replacement for e in edits)]:
        clean = normalize("NFKC", PLACEHOLDER.sub("", value))
        for warning in warnings:
            clean = clean.replace(normalize("NFKC", warning), "")
        for rule in (NUMBERS, FACTS):
            if Counter(rule.findall(clean)) - Counter(rule.findall(norm)):
                return FACT, "删除新增数字、批号、机构或奖项，资质只用明确占位符"
        for word in TERMS:
            if has_unnegated_phrase(clean, word):
                return SECOND, "仍有风险词 " + word
        if fabricated_discount(clean) or fabricated_countdown(clean) or re.search(r"(?:拉高|抬高|虚构).{0,8}(?:原价|标价).{0,32}折", clean):
            return SECOND, "仍有虚假折扣或倒计时"
        if any(redline_hit(clean, e["quote"]) for e in evidence):
            return SECOND, "仍有生效条款的违规示例"
        if re.search(r"(?:保证|承诺|必定|一定).{0,10}(?:拿证|上岸|通过考试|收益|治好)|(?:彻底|快速|有效)(?:治疗|治好|抗炎)", clean):
            return SECOND, "仍有效果保证或医疗断言"
    for warning in warnings:
        if not any(not re.search(r"(?:未标|未写|漏放|忘了|缺少|没写|缺失|没有|补充|补上|建议|补标)[^。；]{0,25}$",
                                 copy[max(0,m.start()-30):m.start()]) for m in re.finditer(re.escape(warning), copy)):
            return SECOND, "缺少必标语 " + warning
    if not edits or not copy.strip() or len(copy) > 12000 or plan.action_type == "not_remediable":
        return FIDELITY, "需要可核对的原句和非空修订稿"
    for _, src, dst in offsets:
        if not fabricated_discount(src) and (Counter(PRICE.findall(src)) != Counter(PRICE.findall(dst))
                or (not any(has_unnegated_phrase(src, word) for word in TERMS)
                    and Counter(NUMBERS.findall(src)) != Counter(NUMBERS.findall(dst)))):
            return FIDELITY, "保留正常价格和数字"
    plan.full_revised_copy = copy
    return None


def seal(session, plan, evidence):
    data = [session, plan.model_dump(), [(e["chunk_id"], e["policy_version"], e["quote"]) for e in evidence]]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
