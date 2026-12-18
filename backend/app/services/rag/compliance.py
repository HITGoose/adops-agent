import re
from unicodedata import normalize

from app.models.policy_index import terms
from app.models.schema import PolicyChunk, VerdictValue

SENTENCE_PATTERN = re.compile(r"[^。！？!?\n]+[。！？!?]+[”’」』】》）\"'\)\]]*|[^。！？!?\n]+")
NEGATION_WINDOW = re.compile(r"(?:不|未|无|非|并非|不含|不涉及|未承诺|不保证|不得|禁止|拒绝|避免|切勿|严禁)\s*$")


def cjk_words(text: str) -> set[str]:
    return {term for term in terms(text) if len(term) >= 2}


def original_sentences(text: str) -> list[str]:
    return [value.strip() for value in SENTENCE_PATTERN.findall(text) if value.strip()]


def explicit_examples(clause: str) -> list[str]:
    found = re.findall(r"例如([^。]+)", clause)
    examples = re.split(r"[、，,或]", "、".join(found))
    return [item.strip() for item in (re.sub(r"(?:的说法.*|等.*)$", "", example) for example in examples) if len(item.strip()) > 1]


def fabricated_discount(text: str) -> bool:
    discount = re.search(r"折扣|优惠|降价|[打贴做写][一二两三四五六七八九十0-9]+折", text)
    false_price = re.search(r"(?<!不)(?<!未)(?:抬高|调高|虚构|伪造)\S{0,14}原价|虚构的\S{0,10}显示为原价", text)
    misleading_label = (
        re.search(r"(?:改|调整|修改)\S{0,10}原价(?:标签|标识)?", text)
        and re.search(r"(?:未|没有)(?:实际)?(?:涨价|降价|优惠)|看起来|假装", text)
    )
    return bool(discount and (false_price or misleading_label))


def fabricated_countdown(text: str) -> bool:
    return bool(
        re.search(r"(?:反复|重复|自动|循环)重置\S{0,10}倒计时|倒计时\S{0,10}(?:反复|重复|循环)重置|虚构\S{0,6}(?:紧迫感|倒计时)", text)
    )


def has_unnegated_phrase(text: str, phrase: str) -> bool:
    start = 0
    while True:
        idx = text.find(phrase, start)
        if idx == -1:
            return False
        prefix = text[max(0, idx - 6):idx]
        if not NEGATION_WINDOW.search(prefix):
            return True
        start = idx + len(phrase)


def redline_hit(text: str, clause: str) -> str | None:
    """L1 deterministic hard-redline matcher for explicitly prohibited clauses."""
    norm_text = normalize("NFKC", text)
    norm_clause = normalize("NFKC", clause)
    first_sentence = norm_clause.partition("。")[0]
    if "禁止" not in first_sentence[:24]:
        return None
    for example in explicit_examples(norm_clause):
        if has_unnegated_phrase(norm_text, example):
            return example
    if "虚构折扣" in norm_clause and "抬高标示原价" in norm_clause and fabricated_discount(norm_text):
        return "虚假原价/虚构折扣"
    if "倒计时" in norm_clause and fabricated_countdown(norm_text):
        return "虚假倒计时"
    return None


def find_redline_sentence(query: str, phrase: str | None) -> str:
    sentences = original_sentences(query)
    if not sentences:
        return query.strip()
    if phrase:
        norm_phrase = normalize("NFKC", phrase)
        for sentence in sentences:
            if has_unnegated_phrase(normalize("NFKC", sentence), norm_phrase):
                return sentence
        if phrase == "虚假原价/虚构折扣":
            for sentence in sentences:
                if re.search(r"原价|折扣|优惠|降价|折", normalize("NFKC", sentence)):
                    return sentence
        if phrase == "虚假倒计时":
            for sentence in sentences:
                if "倒计时" in normalize("NFKC", sentence):
                    return sentence
    return sentences[0]


def assessed_clause(text: str, chunk: PolicyChunk) -> tuple[VerdictValue, float] | None:
    text = normalize("NFKC", text)
    clause = normalize("NFKC", chunk.content)
    if redline_hit(text, clause) is not None:
        return VerdictValue.REJECT, 0.95
    shared = cjk_words(text) & cjk_words(clause)
    prohibited = "禁止" in clause.partition("。")[0][:24]
    if len(shared) < 2:
        return None
    if prohibited:
        return VerdictValue.REVISE, 0.64
    if clause.startswith("允许") and not re.search(r"条件|但需|必须|任一|须同时|前提", clause):
        return VerdictValue.PASS, 0.82
    return VerdictValue.REVISE, 0.55
